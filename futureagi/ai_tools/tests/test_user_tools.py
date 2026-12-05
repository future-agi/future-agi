import uuid

import pytest
from rest_framework import status

from ai_tools.tests.conftest import run_tool

# ===================================================================
# READ TOOLS
# ===================================================================


class TestGetUserTool:
    def test_get_current_user(self, tool_context):
        result = run_tool(
            "get_user", {"user_id": str(tool_context.user.id)}, tool_context
        )

        assert not result.is_error
        assert "User Profile" in result.content
        assert tool_context.user.email in result.content
        assert result.data["user"]["id"] == str(tool_context.user.id)
        assert result.data["user"]["is_active"] is True

    def test_get_nonexistent_user(self, tool_context):
        result = run_tool("get_user", {"user_id": str(uuid.uuid4())}, tool_context)

        assert result.is_error
        assert "Not Found" in result.content

    def test_get_invalid_uuid(self, tool_context):
        result = run_tool("get_user", {"user_id": "not-a-uuid"}, tool_context)

        assert result.is_error


class TestGetOrganizationTool:
    def test_get_organization(self, tool_context):
        result = run_tool("get_organization", {}, tool_context)

        assert not result.is_error
        assert "Organization Details" in result.content
        assert result.data["organization_id"] == str(tool_context.organization.id)
        assert result.data["active_members"] >= 1  # At least the test user
        assert result.data["workspace_count"] >= 1  # At least the test workspace


class TestGetUserPermissionsTool:
    def test_get_permissions(self, tool_context):
        result = run_tool("get_user_permissions", {}, tool_context)

        assert not result.is_error
        assert result.data is not None


class TestListUsersTool:
    def test_list_users(self, tool_context):
        result = run_tool("list_users", {}, tool_context)

        assert not result.is_error
        assert result.data["total"] >= 1
        # The test user should be in the list
        user_ids = [u["id"] for u in result.data["users"]]
        assert str(tool_context.user.id) in user_ids

    def test_list_filter_by_status(self, tool_context):
        result = run_tool("list_users", {"status": "active"}, tool_context)
        assert not result.is_error
        assert result.data["total"] >= 1

        result = run_tool("list_users", {"status": "inactive"}, tool_context)
        assert not result.is_error

    def test_list_search(self, tool_context):
        result = run_tool(
            "list_users",
            {"search": tool_context.user.email[:5]},
            tool_context,
        )
        assert not result.is_error
        assert result.data["total"] >= 1

    def test_list_pagination(self, tool_context):
        result = run_tool("list_users", {"limit": 1, "offset": 0}, tool_context)
        assert not result.is_error
        assert len(result.data["users"]) <= 1


class TestListWorkspaceMembersTool:
    def test_list_current_workspace(self, tool_context):
        result = run_tool("list_workspace_members", {}, tool_context)

        assert not result.is_error
        assert result.data["workspace_id"] == str(tool_context.workspace.id)
        assert result.data["total"] >= 0

    def test_list_specific_workspace(self, tool_context):
        result = run_tool(
            "list_workspace_members",
            {"workspace_id": str(tool_context.workspace.id)},
            tool_context,
        )
        assert not result.is_error

    def test_list_nonexistent_workspace(self, tool_context):
        result = run_tool(
            "list_workspace_members",
            {"workspace_id": str(uuid.uuid4())},
            tool_context,
        )
        assert result.is_error
        assert "Not Found" in result.content


class TestListOrgMembersTool:
    def test_list_org_members(self, tool_context):
        result = run_tool("list_org_members", {}, tool_context)

        assert not result.is_error


class TestListOrganizationsTool:
    def test_list_organizations(self, tool_context):
        result = run_tool("list_organizations", {}, tool_context)

        assert not result.is_error


class TestListApiKeysTool:
    def test_list_api_keys(self, tool_context):
        result = run_tool("list_api_keys", {}, tool_context)

        assert not result.is_error

    def test_list_api_keys_leaves_out_sandbox_ingest_keys(self, tool_context):
        from accounts.models.user import OrgApiKey

        user_key = OrgApiKey.no_workspace_objects.create(
            name="listed-user-key",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
            type="user",
            user=tool_context.user,
        )
        # Created last, so it would head the newest-first list.
        ingest_key = OrgApiKey.no_workspace_objects.create(
            name=f"simulation_export_key {uuid.uuid4()}",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
            type="ingest",
            user=None,
            simulation_agent_id=uuid.uuid4(),
        )

        result = run_tool("list_api_keys", {}, tool_context)

        assert not result.is_error
        assert [key["id"] for key in result.data["api_keys"]] == [str(user_key.id)]
        assert result.data["total"] == 1
        assert str(ingest_key.id) not in result.content
        assert ingest_key.name not in result.content

        # A limit of one still returns the user key, not the newer ingest key.
        limited = run_tool("list_api_keys", {"limit": 1}, tool_context)
        assert [key["id"] for key in limited.data["api_keys"]] == [str(user_key.id)]

        # Asking for the type by name finds nothing either.
        by_type = run_tool("list_api_keys", {"key_type": "ingest"}, tool_context)
        assert not by_type.is_error
        assert by_type.data["api_keys"] == []
        assert by_type.data["total"] == 0


# ===================================================================
# WRITE TOOLS: who may act
# ===================================================================


def _acting_context(tool_context, *, legacy_role, level):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from ai_tools.base import ToolContext
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    workspace_role, workspace_level = (
        (OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN)
        if level >= Level.ADMIN
        else (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER)
    )
    actor = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=legacy_role,
        org_level=level,
        ws_role=workspace_role,
        ws_level=workspace_level,
        prefix="tool-actor",
    )
    return ToolContext(
        user=actor,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
    )


def _member_in_the_organization(tool_context, *, legacy_role=None, level=None):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    return _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=legacy_role or OrganizationRoles.MEMBER,
        org_level=level or Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="tool-target",
    )


def _someone_elses_key(tool_context):
    from accounts.models.user import OrgApiKey

    return OrgApiKey.no_workspace_objects.create(
        name=f"team key {uuid.uuid4().hex[:6]}",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        type="user",
        user=tool_context.user,
    )


USER_WRITE_TOOLS = [
    ("create_api_key", lambda owner, target: {"name": f"k-{uuid.uuid4().hex[:6]}"}),
    (
        "revoke_api_key",
        lambda owner, target: {"key_id": str(_someone_elses_key(owner).id)},
    ),
    (
        "update_user_role",
        lambda owner, target: {
            "user_id": str(target.id),
            "new_role": "Admin",
            "level": "org",
        },
    ),
    ("remove_user", lambda owner, target: {"user_id": str(target.id)}),
    ("deactivate_user", lambda owner, target: {"user_id": str(target.id)}),
    (
        "add_workspace_member",
        lambda owner, target: {
            "workspace_id": str(owner.workspace.id),
            "user_id": str(target.id),
            "role": "workspace_member",
        },
    ),
    ("create_workspace", lambda owner, target: {"name": f"ws-{uuid.uuid4().hex[:6]}"}),
    (
        "update_workspace",
        lambda owner, target: {
            "workspace_id": str(owner.workspace.id),
            "description": "updated by a tool",
        },
    ),
    (
        "invite_users",
        lambda owner, target: {"emails": [f"new-{uuid.uuid4().hex[:6]}@futureagi.com"]},
    ),
]

TARGET_OWNER_TOOLS = ["update_user_role", "remove_user", "deactivate_user"]


@pytest.mark.parametrize(("tool_name", "params_for"), USER_WRITE_TOOLS)
def test_a_member_of_the_organization_cannot_run_user_write_tools(
    tool_context, tool_name, params_for
):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.MEMBER
    )
    target = _member_in_the_organization(tool_context)

    result = run_tool(tool_name, params_for(tool_context, target), actor)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content


@pytest.mark.parametrize(("tool_name", "params_for"), USER_WRITE_TOOLS)
def test_an_admin_of_the_organization_runs_user_write_tools(
    tool_context, tool_name, params_for
):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = run_tool(tool_name, params_for(tool_context, target), actor)

    assert not result.is_error, result.content


@pytest.mark.parametrize(
    ("inviter_role", "invited_role", "allowed"),
    [
        ("Admin", "Owner", False),
        ("Admin", "Admin", True),
        ("Owner", "Owner", True),
    ],
)
def test_an_invite_grants_at_most_the_inviters_level(
    tool_context, inviter_role, invited_role, allowed
):
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    legacy = {
        "Admin": (OrganizationRoles.ADMIN, Level.ADMIN),
        "Owner": (OrganizationRoles.OWNER, Level.OWNER),
    }[inviter_role]
    actor = _acting_context(tool_context, legacy_role=legacy[0], level=legacy[1])
    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": invited_role}, actor)

    assert result.is_error is not allowed, result.content
    created = User.objects.filter(email=email).first()
    if allowed:
        assert created is not None
        assert created.organization_role == invited_role
    else:
        assert "role above your own" in result.content
        assert created is None


def _org_membership_of(user, organization):
    from accounts.models.organization_membership import OrganizationMembership

    return OrganizationMembership.all_objects.filter(
        user=user, organization=organization, deleted=False
    ).first()


def _assert_invited_as(tool_context, user, *, org_role, ws_role):
    """``user`` holds what a Members page invite gives once accepted."""
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    membership = _org_membership_of(user, tool_context.organization)
    assert membership is not None
    assert (membership.role, membership.level, membership.is_active) == (
        org_role,
        Level.STRING_TO_LEVEL[org_role],
        True,
    )
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=user, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level, seat.is_active) == (
        ws_role,
        Level.STRING_TO_LEVEL[ws_role],
        True,
    )
    assert seat.organization_membership_id == membership.id
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=user.email
    )
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == user.id


@pytest.mark.parametrize(
    ("role", "org_role", "ws_role"),
    [
        ("workspace_member", "Member", "workspace_member"),
        ("Admin", "Admin", "workspace_admin"),
    ],
)
def test_an_invite_through_the_assistant_makes_a_new_user_a_member(
    tool_context, role, org_role, ws_role
):
    from accounts.models.user import User

    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": role}, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["created"]
    created = User.objects.get(email=email)
    _assert_invited_as(tool_context, created, org_role=org_role, ws_role=ws_role)


def test_an_invite_through_the_assistant_makes_a_user_without_a_membership_a_member(
    tool_context,
):
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    existing = User.objects.create_user(
        email=f"no-membership-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="No Membership",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    assert _org_membership_of(existing, tool_context.organization) is None

    result = run_tool(
        "invite_users", {"emails": [existing.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    _assert_invited_as(
        tool_context, existing, org_role="Member", ws_role="workspace_member"
    )


def test_an_admin_cannot_invite_an_active_owner_through_the_assistant(
    tool_context,
):
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _actor_at(tool_context, "Admin")
    owner = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    other = _another_workspace(tool_context)

    result = run_tool(
        "invite_users",
        {"emails": [owner.email], "role": "Member", "workspace_ids": [str(other.id)]},
        actor,
    )

    # The Admin could not grant Owner, so no invite is written at that level.
    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [owner.email]
    assert "Members page" in result.data["errors"][0]["error"]
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=owner.email
    ).exists()
    membership = _org_membership_of(owner, tool_context.organization)
    assert (membership.role, membership.level, membership.is_active) == (
        "Owner",
        Level.OWNER,
        True,
    )
    assert not WorkspaceMembership._base_manager.filter(
        user=owner, workspace=other
    ).exists()


def test_an_invite_through_the_assistant_never_lowers_a_member(tool_context):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _actor_at(tool_context, "Owner")
    owner = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    other = _another_workspace(tool_context)

    result = run_tool(
        "invite_users",
        {"emails": [owner.email], "role": "Member", "workspace_ids": [str(other.id)]},
        actor,
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    membership = _org_membership_of(owner, tool_context.organization)
    assert (membership.role, membership.level, membership.is_active) == (
        "Owner",
        Level.OWNER,
        True,
    )
    # The invite went through accept(): it is accepted, and the new seat is
    # tied to the Owner membership it kept.
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=owner.email
    )
    assert (invite.status, invite.level) == (InviteStatus.ACCEPTED, Level.OWNER)
    seat = WorkspaceMembership.no_workspace_objects.get(user=owner, workspace=other)
    assert (seat.level, seat.is_active, seat.organization_membership_id) == (
        Level.WORKSPACE_MEMBER,
        True,
        membership.id,
    )


def _legacy_account(tool_context, organization_role):
    """An account the tool made before: a legacy role and no membership rows."""
    from accounts.models.user import User

    account = User.objects.create_user(
        email=f"legacy-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Legacy Account",
        organization=tool_context.organization,
        organization_role=organization_role,
    )
    assert _org_membership_of(account, tool_context.organization) is None
    return account


def _actor_at(tool_context, org_role):
    from tfc.constants.levels import Level

    return _acting_context(
        tool_context, legacy_role=org_role, level=Level.STRING_TO_LEVEL[org_role]
    )


@pytest.mark.parametrize(
    ("actor_role", "legacy_role"),
    [
        ("Admin", "Admin"),
        ("Admin", "Viewer"),
        ("Owner", "Owner"),
        ("Owner", "Admin"),
    ],
)
@pytest.mark.parametrize("role", [None, "Viewer"])
def test_an_invite_through_the_assistant_keeps_a_legacy_role(
    tool_context, actor_role, legacy_role, role
):
    actor = _actor_at(tool_context, actor_role)
    account = _legacy_account(tool_context, legacy_role)
    params = {"emails": [account.email]}
    if role is not None:
        params["role"] = role

    result = run_tool("invite_users", params, actor)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    # Neither the default role (organization Member when the account has no
    # level) nor Viewer moves the legacy level.
    _assert_invited_as(
        tool_context,
        account,
        org_role=legacy_role,
        ws_role="workspace_member" if role is None else "workspace_viewer",
    )
    membership = _org_membership_of(account, tool_context.organization)
    assert membership.invited_by_id == actor.user.id


@pytest.mark.parametrize("role", [None, "Member", "Admin"])
def test_an_admin_cannot_turn_a_legacy_owner_into_an_owner_membership(
    tool_context, role
):
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership

    actor = _actor_at(tool_context, "Admin")
    account = _legacy_account(tool_context, "Owner")
    params = {"emails": [account.email]}
    if role is not None:
        params["role"] = role

    result = run_tool("invite_users", params, actor)

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [account.email]
    assert "above what you can grant" in result.data["errors"][0]["error"]
    assert _org_membership_of(account, tool_context.organization) is None
    assert not WorkspaceMembership._base_manager.filter(user=account).exists()
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=account.email
    ).exists()
    account.refresh_from_db()
    assert account.organization_role == "Owner"


@pytest.mark.parametrize(
    ("actor_role", "legacy_role", "role", "org_role", "ws_role"),
    [
        ("Admin", "Viewer", "Admin", "Admin", "workspace_admin"),
        ("Owner", "Admin", "Owner", "Owner", "workspace_admin"),
    ],
)
def test_an_invite_through_the_assistant_raises_a_legacy_role(
    tool_context, actor_role, legacy_role, role, org_role, ws_role
):
    actor = _actor_at(tool_context, actor_role)
    account = _legacy_account(tool_context, legacy_role)

    result = run_tool(
        "invite_users", {"emails": [account.email], "role": role}, actor
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    _assert_invited_as(tool_context, account, org_role=org_role, ws_role=ws_role)
    membership = _org_membership_of(account, tool_context.organization)
    assert membership.invited_by_id == actor.user.id


def test_an_invite_through_the_assistant_leaves_a_deactivated_account_off(
    tool_context,
):
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    account = User.objects.create_user(
        email=f"turned-off-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Turned Off",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    account.is_active = False
    account.save()
    assert account.is_deactivated

    result = run_tool(
        "invite_users", {"emails": [account.email], "role": "Member"}, tool_context
    )

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [account.email]
    assert _org_membership_of(account, tool_context.organization) is None
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=account.email
    ).exists()
    account.refresh_from_db()
    assert account.is_active is False


def _another_workspace(tool_context):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name=f"Tool Workspace {uuid.uuid4().hex[:6]}",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


def test_a_reinvite_through_the_assistant_keeps_a_higher_workspace_seat(
    tool_context,
):
    from accounts.models.workspace import WorkspaceMembership
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    # An organization Member who is Workspace Admin of the current workspace.
    member = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="tool-ws-admin",
    )
    other = _another_workspace(tool_context)

    result = run_tool(
        "invite_users",
        {
            "emails": [member.email],
            "workspace_ids": [str(tool_context.workspace.id), str(other.id)],
        },
        actor,
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    seats = {
        seat.workspace_id: (seat.role, seat.level, seat.is_active)
        for seat in WorkspaceMembership.no_workspace_objects.filter(user=member)
    }
    # The higher seat is kept; the new seat gets the requested level.
    assert seats == {
        tool_context.workspace.id: ("workspace_admin", Level.WORKSPACE_ADMIN, True),
        other.id: ("workspace_member", Level.WORKSPACE_MEMBER, True),
    }
    membership = _org_membership_of(member, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, True)


def _never_activated_invitee(tool_context):
    """An account a Members page invite made and that was never activated:
    inactive, with an inviter, and an inactive membership waiting for the
    accept."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    account = User.objects.create_user(
        email=f"invitee-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Invitee",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
        invited_by=tool_context.user,
        is_active=False,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=account,
        organization=tool_context.organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": False,
        },
    )
    assert account.is_deactivated is False
    return account


def _pending_invite_for(tool_context, account, *, level, seats, invited_by):
    """A pending invite for ``account``; ``seats`` is (workspace, level)
    pairs."""
    from accounts.models.organization_invite import OrganizationInvite

    return OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=account.email,
        level=level,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": ws_level}
            for workspace, ws_level in seats
        ],
        invited_by=invited_by,
    )


def _has_active_access(account, organization):
    """Any active membership or seat here, in any workspace."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    return (
        OrganizationMembership._base_manager.filter(
            user=account, organization=organization, is_active=True
        ).exists()
        or WorkspaceMembership._base_manager.filter(
            user=account, workspace__organization=organization, is_active=True
        ).exists()
    )


def test_an_invite_through_the_assistant_leaves_a_new_invitee_pending(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    send = mocker.patch("accounts.utils.send_invite_email")
    accept = mocker.spy(OrganizationInvite, "accept")
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    account = _never_activated_invitee(tool_context)

    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    accept.assert_not_called()
    assert not _has_active_access(account, tool_context.organization)
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=account.email
    )
    assert invite.status == InviteStatus.PENDING
    assert invite.level == Level.MEMBER
    assert invite.workspace_access == [
        {
            "workspace_id": str(tool_context.workspace.id),
            "level": Level.WORKSPACE_MEMBER,
        }
    ]
    send.assert_called_once_with(account.email, tool_context.organization, actor.user)
    account.refresh_from_db()
    assert account.is_active is False


def test_an_invite_through_the_assistant_leaves_a_higher_pending_invite(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    account = _never_activated_invitee(tool_context)
    first, second = _another_workspace(tool_context), _another_workspace(tool_context)
    # Sent by the Owner on the Members page: Admin, in two other workspaces.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.ADMIN,
        seats=[(first, Level.WORKSPACE_ADMIN), (second, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    before = (pending.level, pending.workspace_access, pending.invited_by_id)

    # A workspace-only invite into a third workspace, the current one: it
    # neither lowers the invite to Member nor drops the two workspaces.
    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [account.email]
    assert "Already invited" in result.data["errors"][0]["error"]
    pending.refresh_from_db()
    assert pending.status == InviteStatus.PENDING
    assert (pending.level, pending.workspace_access, pending.invited_by_id) == before
    assert OrganizationInvite.objects.filter(target_email=account.email).count() == 1
    send.assert_not_called()
    assert not _has_active_access(account, tool_context.organization)


def test_an_invite_through_the_assistant_keeps_a_pending_invites_offer(
    tool_context, mocker
):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    mocker.patch("accounts.utils.send_invite_email")
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    account = _never_activated_invitee(tool_context)
    other = _another_workspace(tool_context)
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[(other, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )

    # A lower role, into the current workspace only.
    result = run_tool(
        "invite_users", {"emails": [account.email], "role": "Viewer"}, actor
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    pending.refresh_from_db()
    # The higher level and the other workspace's seat stay; the current
    # workspace is added at the requested level.
    assert pending.level == Level.MEMBER
    assert {
        entry["workspace_id"]: entry["level"] for entry in pending.workspace_access
    } == {
        str(other.id): Level.WORKSPACE_MEMBER,
        str(tool_context.workspace.id): Level.WORKSPACE_VIEWER,
    }
    assert pending.invited_by_id == actor.user.id
    assert not _has_active_access(account, tool_context.organization)


def test_an_owners_workspace_only_invite_keeps_a_pending_admin_offer(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level

    mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Owner")
    account = _never_activated_invitee(tool_context)
    first, second = _another_workspace(tool_context), _another_workspace(tool_context)
    # Sent on the Members page: Admin, in workspaces A and B.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.ADMIN,
        seats=[(first, Level.WORKSPACE_ADMIN), (second, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )

    # A workspace-only invite into workspace C, the current one.
    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    pending.refresh_from_db()
    # Not Member in C only: Admin stays, with A and B, and C is added.
    assert (pending.status, pending.level) == (InviteStatus.PENDING, Level.ADMIN)
    assert {
        entry["workspace_id"]: entry["level"] for entry in pending.workspace_access
    } == {
        str(first.id): Level.WORKSPACE_ADMIN,
        str(second.id): Level.WORKSPACE_ADMIN,
        str(tool_context.workspace.id): Level.WORKSPACE_MEMBER,
    }
    assert not _has_active_access(account, tool_context.organization)


def test_an_invite_for_an_active_member_leaves_a_higher_pending_invite(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    accept = mocker.spy(OrganizationInvite, "accept")
    actor = _actor_at(tool_context, "Admin")
    member = _member_in_the_organization(tool_context)
    first, second = _another_workspace(tool_context), _another_workspace(tool_context)
    other = _another_workspace(tool_context)
    pending = _pending_invite_for(
        tool_context,
        member,
        level=Level.ADMIN,
        seats=[(first, Level.WORKSPACE_ADMIN), (second, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    before = (pending.level, pending.workspace_access, pending.invited_by_id)

    result = run_tool(
        "invite_users",
        {"emails": [member.email], "workspace_ids": [str(other.id)]},
        actor,
    )

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [member.email]
    assert "Already invited" in result.data["errors"][0]["error"]
    accept.assert_not_called()
    pending.refresh_from_db()
    assert pending.status == InviteStatus.PENDING
    assert (pending.level, pending.workspace_access, pending.invited_by_id) == before
    membership = _org_membership_of(member, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, True)
    assert not WorkspaceMembership._base_manager.filter(
        user=member, workspace__in=[first, second, other]
    ).exists()


def test_a_merged_pending_invite_keeps_a_higher_workspace_seat(tool_context):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _actor_at(tool_context, "Admin")
    # An active organization Member who is Workspace Admin of workspace A,
    # the current one.
    member = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="tool-ws-admin",
    )
    # A stale pending invite offers A at workspace member.
    pending = _pending_invite_for(
        tool_context,
        member,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )
    other = _another_workspace(tool_context)

    # An invite into workspace C only, which merges the pending invite's A.
    result = run_tool(
        "invite_users",
        {"emails": [member.email], "workspace_ids": [str(other.id)]},
        actor,
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    pending.refresh_from_db()
    assert pending.status == InviteStatus.ACCEPTED
    assert OrganizationInvite.objects.filter(target_email=member.email).count() == 1
    seats = {
        seat.workspace_id: (seat.role, seat.level, seat.is_active)
        for seat in WorkspaceMembership.no_workspace_objects.filter(user=member)
    }
    # A keeps its workspace admin seat; C is added at the requested level.
    assert seats == {
        tool_context.workspace.id: ("workspace_admin", Level.WORKSPACE_ADMIN, True),
        other.id: ("workspace_member", Level.WORKSPACE_MEMBER, True),
    }
    membership = _org_membership_of(member, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, True)


def test_an_invite_reads_the_accounts_level_under_a_row_lock(tool_context, mocker):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.services import organization_access

    member = _member_in_the_organization(tool_context)
    users = f'"{User._meta.db_table}"'
    memberships = f'"{OrganizationMembership._meta.db_table}"'
    invites = f'"{OrganizationInvite._meta.db_table}"'
    read_level = organization_access.membership_level
    # For each read of the invited account's level: how many queries ran
    # before it, so the index its own queries start at.
    level_reads = []

    with CaptureQueriesContext(connection) as queries:

        def record_then_read(user, organization):
            if user.pk == member.pk:
                level_reads.append(len(queries.captured_queries))
            return read_level(user, organization)

        mocker.patch.object(
            organization_access, "membership_level", side_effect=record_then_read
        )
        result = run_tool(
            "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
        )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    sqls = [q["sql"] for q in queries.captured_queries]
    user_locks = [
        i for i, sql in enumerate(sqls) if users in sql and "FOR NO KEY UPDATE" in sql
    ]
    membership_locks = [
        i
        for i, sql in enumerate(sqls)
        if memberships in sql and sql.startswith("SELECT") and "FOR UPDATE" in sql
    ]
    invite_writes = [
        i
        for i, sql in enumerate(sqls)
        if invites in sql and sql.startswith(("INSERT", "UPDATE"))
    ]
    assert user_locks, sqls
    assert membership_locks, sqls
    assert invite_writes, sqls
    assert level_reads, sqls
    # Both are locked before the account's level is read, so the read sees
    # a role change or removal committed first, or holds it off.
    assert user_locks[0] < level_reads[0], sqls
    assert membership_locks[0] < level_reads[0], sqls
    # And before the invite is written from the level read.
    assert user_locks[0] < invite_writes[0], sqls
    assert membership_locks[0] < invite_writes[0], sqls


def test_an_invite_naming_a_workspace_of_another_organization_is_refused(
    tool_context,
):
    from accounts.models.organization import Organization
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership

    foreign_org = Organization.objects.create(name="Foreign Tool Org")
    foreign_workspace = Workspace.objects.create(
        name="Foreign Tool Workspace",
        organization=foreign_org,
        is_default=True,
        is_active=True,
        created_by=tool_context.user,
    )
    member = _member_in_the_organization(tool_context)
    new_email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool(
        "invite_users",
        {
            "emails": [member.email, new_email],
            "role": "Member",
            "workspace_ids": [
                str(tool_context.workspace.id),
                str(foreign_workspace.id),
            ],
        },
        tool_context,
    )

    assert result.is_error, result.content
    assert result.error_code == "NOT_FOUND", result.content
    assert not User.objects.filter(email=new_email).exists()
    assert not OrganizationInvite.objects.filter(
        target_email__in=[member.email, new_email]
    ).exists()
    emails = [member.email, new_email]
    assert not OrganizationMembership.all_objects.filter(
        organization=foreign_org, user__email__in=emails
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        workspace=foreign_workspace, user__email__in=emails
    ).exists()


def test_an_invite_through_the_assistant_resends_an_expired_pending_invite(
    tool_context, mocker
):
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models.organization_invite import OrganizationInvite
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    account = _never_activated_invitee(tool_context)
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )
    OrganizationInvite.objects.filter(pk=pending.pk).update(
        created_at=timezone.now() - timedelta(days=10)
    )
    pending.refresh_from_db()
    assert pending.is_expired

    result = run_tool(
        "invite_users", {"emails": [account.email], "role": "Member"}, actor
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    pending.refresh_from_db()
    assert not pending.is_expired
    send.assert_called_once_with(account.email, tool_context.organization, actor.user)
    assert not _has_active_access(account, tool_context.organization)


def test_an_invite_into_an_organization_the_caller_cannot_manage_is_refused(
    tool_context,
):
    from accounts.models.organization import Organization
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from ai_tools.base import ToolContext

    other_org = Organization.objects.create(name="Unmanaged Tool Org")
    other_workspace = Workspace.objects.create(
        name="Unmanaged Tool Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=tool_context.user,
    )
    outside = ToolContext(
        user=tool_context.user, organization=other_org, workspace=other_workspace
    )
    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": "Member"}, outside)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert not User.objects.filter(email=email).exists()
    assert not OrganizationMembership.all_objects.filter(user__email=email).exists()
    assert not OrganizationInvite.objects.filter(target_email=email).exists()


def test_the_creator_of_a_key_revokes_it(tool_context):
    from accounts.models.user import OrgApiKey
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    own_key = OrgApiKey.no_workspace_objects.create(
        name="my key",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        type="user",
        user=actor.user,
    )

    result = run_tool("revoke_api_key", {"key_id": str(own_key.id)}, actor)

    assert not result.is_error, result.content
    own_key.refresh_from_db()
    assert own_key.enabled is False


def test_the_platform_export_key_cannot_be_revoked(tool_context):
    from accounts.models.user import OrgApiKey

    emit = OrgApiKey.no_workspace_objects.create(
        name="platform_emit_key",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        type="platform_emit",
        user=None,
    )

    result = run_tool("revoke_api_key", {"key_id": str(emit.id)}, tool_context)

    assert result.is_error
    assert "Not Found" in result.content
    emit.refresh_from_db()
    assert emit.enabled is True


def test_a_revoke_keeps_a_deletion_committed_after_its_lookup(tool_context, mocker):
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models.user import OrgApiKey
    from accounts.services import organization_access

    key = _someone_elses_key(tool_context)
    deleted_at = timezone.now() - timedelta(minutes=5)
    allow = organization_access.can_switch_key

    def delete_then_allow(*args, **kwargs):
        # Runs after the tool's lookup: the REST delete commits in this window.
        other = OrgApiKey.no_workspace_objects.get(pk=key.pk)
        other.deleted = True
        other.deleted_at = deleted_at
        other.save(update_fields=["deleted", "deleted_at"])
        return allow(*args, **kwargs)

    mocker.patch.object(
        organization_access, "can_switch_key", side_effect=delete_then_allow
    )

    result = run_tool("revoke_api_key", {"key_id": str(key.id)}, tool_context)

    assert result.is_error
    assert "Not Found" in result.content
    stored = OrgApiKey.all_objects.get(pk=key.pk)
    assert stored.deleted is True
    assert stored.deleted_at == deleted_at
    assert stored.enabled is True
    assert not OrgApiKey.no_workspace_objects.filter(pk=key.pk).exists()


def test_a_revoke_evicts_the_key_from_collector_caches_after_commit(
    tool_context, mocker, django_capture_on_commit_callbacks
):
    key = _someone_elses_key(tool_context)
    publish = mocker.patch("accounts.key_cache.publish_key_revocation")

    with django_capture_on_commit_callbacks(execute=True):
        result = run_tool("revoke_api_key", {"key_id": str(key.id)}, tool_context)
        publish.assert_not_called()

    assert not result.is_error, result.content
    publish.assert_called_once_with(key.api_key, key.secret_key)
    key.refresh_from_db()
    assert key.enabled is False
    assert key.deleted is False


def test_a_revoke_rereads_the_key_under_a_row_lock(tool_context):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.user import OrgApiKey

    key = _someone_elses_key(tool_context)
    table = f'"{OrgApiKey._meta.db_table}"'

    with CaptureQueriesContext(connection) as queries:
        result = run_tool("revoke_api_key", {"key_id": str(key.id)}, tool_context)

    assert not result.is_error, result.content
    on_keys = [q["sql"] for q in queries.captured_queries if table in q["sql"]]
    locks = [i for i, sql in enumerate(on_keys) if "FOR UPDATE" in sql]
    writes = [i for i, sql in enumerate(on_keys) if sql.startswith("UPDATE")]
    assert locks, on_keys
    assert writes, on_keys
    assert locks[0] < writes[0], on_keys
    key.refresh_from_db()
    assert key.enabled is False


def test_a_revoke_refuses_a_key_disabled_after_its_lookup(
    tool_context, mocker, django_capture_on_commit_callbacks
):
    from accounts.models.user import OrgApiKey
    from accounts.services import organization_access

    key = _someone_elses_key(tool_context)
    allow = organization_access.can_switch_key
    disabled = {}

    def disable_then_allow(actor, api_key, *args, **kwargs):
        # Runs after the tool's lookup, which still saw the key enabled.
        assert api_key.enabled is True
        other = OrgApiKey.no_workspace_objects.get(pk=key.pk)
        other.enabled = False
        other.save(update_fields=["enabled"])
        other.refresh_from_db()
        disabled["updated_at"] = other.updated_at
        return allow(actor, api_key, *args, **kwargs)

    mocker.patch.object(
        organization_access, "can_switch_key", side_effect=disable_then_allow
    )

    with django_capture_on_commit_callbacks() as callbacks:
        result = run_tool("revoke_api_key", {"key_id": str(key.id)}, tool_context)

    assert result.is_error
    assert result.error_code == "VALIDATION_ERROR", result.content
    assert "already revoked" in result.content
    assert callbacks == []
    stored = OrgApiKey.no_workspace_objects.get(pk=key.pk)
    assert stored.enabled is False
    assert stored.updated_at == disabled["updated_at"]


@pytest.mark.parametrize(
    ("tool_name", "params_for"),
    [call for call in USER_WRITE_TOOLS if call[0] in TARGET_OWNER_TOOLS],
)
def test_an_admin_cannot_change_an_owner_of_the_organization(
    tool_context, tool_name, params_for
):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    owner = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.MEMBER, level=Level.OWNER
    )

    result = run_tool(tool_name, params_for(tool_context, owner), actor)

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    owner.refresh_from_db()
    assert owner.is_active is True


def test_a_demotion_through_the_assistant_takes_away_admin_access(tool_context):
    from accounts.models.organization_membership import OrganizationMembership
    from ai_tools.base import ToolContext
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )

    result = run_tool(
        "update_user_role",
        {"user_id": str(target.id), "new_role": "Member", "level": "org"},
        actor,
    )

    assert not result.is_error, result.content
    membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert (membership.level, membership.role) == (Level.MEMBER, "Member")
    as_target = ToolContext(
        user=target,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
    )
    refused = run_tool("create_api_key", {"name": "after demotion"}, as_target)
    assert refused.error_code == "PERMISSION_DENIED", refused.content


def test_a_workspace_role_change_through_the_assistant_moves_its_level(tool_context):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = run_tool(
        "update_user_role",
        {
            "user_id": str(target.id),
            "new_role": "workspace_viewer",
            "level": "workspace",
            "workspace_id": str(tool_context.workspace.id),
        },
        actor,
    )

    assert not result.is_error, result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)


def test_an_unknown_role_is_refused_before_anything_changes(tool_context):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = run_tool(
        "update_user_role",
        {"user_id": str(target.id), "new_role": "workspace_admin", "level": "org"},
        actor,
    )

    assert result.error_code == "VALIDATION_ERROR", result.content


# ===================================================================
# WRITE TOOLS: turning an account off and back on
# ===================================================================

MEMBER_REACTIVATE_URL = "/accounts/organization/members/reactivate/"


def _reactivate_as(actor, workspace, target):
    """Post Reactivate for ``target`` as ``actor`` in ``workspace``'s
    organization."""
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=actor)
    client.set_workspace(workspace)
    try:
        return client.post(
            MEMBER_REACTIVATE_URL, {"user_id": str(target.id)}, format="json"
        )
    finally:
        client.stop_workspace_injection()


def _second_organization_with_membership(target, *, membership_active=False):
    """An owner and workspace of a second organization, in which ``target``
    has a membership, inactive unless ``membership_active``."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    second_org = Organization.objects.create(name="Second Tool Org")
    second_owner = User.objects.create_user(
        email=f"second-owner-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Second Owner",
        organization=second_org,
        organization_role=OrganizationRoles.OWNER,
    )
    owner_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=second_owner,
        organization=second_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    second_workspace = Workspace.objects.create(
        name="Second Tool Workspace",
        organization=second_org,
        is_default=True,
        is_active=True,
        created_by=second_owner,
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=second_owner,
        workspace=second_workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": owner_membership,
            "is_active": True,
        },
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=target,
        organization=second_org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": membership_active,
        },
    )
    return second_owner, second_workspace


@pytest.mark.parametrize("tool_name", ["deactivate_user", "remove_user"])
def test_an_account_turned_off_by_a_tool_comes_back_only_through_its_organization(
    tool_context, tool_name
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    org = tool_context.organization
    target = _member_in_the_organization(tool_context)
    second_owner, second_workspace = _second_organization_with_membership(target)

    # Run before any request: the API client clears the workspace context.
    result = run_tool(tool_name, {"user_id": str(target.id)}, tool_context)

    assert not result.is_error, result.content
    target.refresh_from_db()
    assert target.is_active is False
    assert target.deactivation_source == str(org.id)
    assert not OrganizationMembership.all_objects.filter(
        user=target, organization=org, is_active=True
    ).exists()

    # Another organization's Reactivate leaves the account off.
    refused = _reactivate_as(second_owner, second_workspace, target)

    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    target.refresh_from_db()
    assert target.is_active is False
    assert target.deactivation_source == str(org.id)

    # This organization's Reactivate brings it back.
    resp = _reactivate_as(tool_context.user, tool_context.workspace, target)

    assert resp.status_code == status.HTTP_200_OK, resp.content
    target.refresh_from_db()
    assert target.is_active is True
    assert target.deactivation_source is None
    assert OrganizationMembership.all_objects.filter(
        user=target, organization=org, is_active=True, deleted=False
    ).exists()
    assert WorkspaceMembership.all_objects.filter(
        user=target,
        workspace=tool_context.workspace,
        is_active=True,
        deleted=False,
    ).exists()
    assert not OrganizationMembership.all_objects.filter(
        user=target, organization=second_workspace.organization, is_active=True
    ).exists()


@pytest.mark.parametrize("tool_name", ["deactivate_user", "remove_user"])
def test_an_account_active_in_another_organization_stays_on(tool_context, tool_name):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    org = tool_context.organization
    target = _member_in_the_organization(tool_context)
    _, second_workspace = _second_organization_with_membership(
        target, membership_active=True
    )

    result = run_tool(tool_name, {"user_id": str(target.id)}, tool_context)

    assert not result.is_error, result.content
    target.refresh_from_db()
    assert target.is_active is True
    assert target.deactivation_source is None
    # Its membership here is inactive but kept.
    assert OrganizationMembership.all_objects.filter(
        user=target, organization=org, is_active=False, deleted=False
    ).exists()
    assert not OrganizationMembership.all_objects.filter(
        user=target, organization=org, is_active=True
    ).exists()
    assert not WorkspaceMembership.all_objects.filter(
        user=target, workspace__organization=org, is_active=True
    ).exists()
    # The other organization's membership is untouched.
    assert OrganizationMembership.all_objects.filter(
        user=target,
        organization=second_workspace.organization,
        is_active=True,
        deleted=False,
    ).exists()
    if tool_name == "deactivate_user":
        assert result.data["is_active"] is True
        assert "Deactivated in this organization" in result.content
