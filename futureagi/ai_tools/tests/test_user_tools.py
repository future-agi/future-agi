import uuid

import pytest
from rest_framework import status

from accounts.services.workspace_membership import WORKSPACE_ROLE_VALUES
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

    def test_profile_leaves_out_memberships_in_other_organizations(self, tool_context):
        from accounts.models.organization import Organization
        from accounts.models.organization_membership import OrganizationMembership
        from ai_tools.base import ToolContext
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        other_org = Organization.objects.create(
            name=f"Elsewhere Org {uuid.uuid4().hex[:8]}"
        )
        target = _member_in_the_organization(tool_context)
        OrganizationMembership.no_workspace_objects.create(
            user=target,
            organization=other_org,
            role=OrganizationRoles.OWNER,
            level=Level.OWNER,
            is_active=True,
        )
        actor = _acting_context(
            tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
        )
        assert not OrganizationMembership.no_workspace_objects.filter(
            user=actor.user, organization=other_org
        ).exists()

        result = run_tool("get_user", {"user_id": str(target.id)}, actor)

        assert not result.is_error, result.content
        assert result.data["user"]["id"] == str(target.id)
        memberships = result.data["user"]["organization_memberships"]
        assert [m["organization_id"] for m in memberships] == [
            str(tool_context.organization.id)
        ]
        as_text = result.content + repr(result.data)
        assert other_org.name not in as_text
        assert str(other_org.id) not in as_text
        assert OrganizationRoles.OWNER.value not in as_text

        # The user still sees the other organization in their own list.
        as_target = ToolContext(
            user=target,
            organization=tool_context.organization,
            workspace=tool_context.workspace,
            support_session=False,
        )
        own_list = run_tool("list_organizations", {}, as_target)
        assert not own_list.is_error, own_list.content
        listed = {org["id"]: org for org in own_list.data["organizations"]}
        assert listed[str(other_org.id)]["role"] == OrganizationRoles.OWNER

    def test_profile_leaves_out_seats_in_other_organizations(self, tool_context):
        from accounts.models.workspace import WorkspaceMembership
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        target = _member_in_the_organization(tool_context)
        _, other_workspace = _second_organization_with_membership(
            target, membership_active=True
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=target,
            workspace=other_workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )

        result = run_tool("get_user", {"user_id": str(target.id)}, tool_context)

        assert not result.is_error, result.content
        seats = result.data["user"]["workspace_memberships"]
        seat_ids = {seat["workspace_id"] for seat in seats}
        assert str(tool_context.workspace.id) in seat_ids
        assert str(other_workspace.id) not in seat_ids
        assert str(other_workspace.id) not in result.content
        assert other_workspace.name not in result.content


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

    @pytest.mark.parametrize("bound_to", ["primary", "invited"])
    def test_a_session_bound_to_one_organization_lists_only_that_one(
        self, tool_context, bound_to
    ):
        from ai_tools.base import ToolContext

        target = _member_in_the_organization(tool_context)
        _, second_workspace = _second_organization_with_membership(
            target, membership_active=True
        )
        home_org = tool_context.organization
        second_org = second_workspace.organization

        # Without a bound session the user sees both organizations.
        unbound = ToolContext(
            user=target, organization=home_org, workspace=tool_context.workspace
        )
        everything = run_tool("list_organizations", {}, unbound)
        assert not everything.is_error, everything.content
        unbound_ids = {entry["id"] for entry in everything.data["organizations"]}
        assert str(home_org.id) in unbound_ids
        assert str(second_org.id) in unbound_ids

        if bound_to == "primary":
            org, workspace, other = home_org, tool_context.workspace, second_org
        else:
            org, workspace, other = second_org, second_workspace, home_org
        bound = ToolContext(
            user=target,
            organization=org,
            workspace=workspace,
            scoped_organization_id=org.id,
        )

        result = run_tool("list_organizations", {}, bound)

        assert not result.is_error, result.content
        listed = result.data["organizations"]
        assert [entry["id"] for entry in listed] == [str(org.id)]
        assert listed[0]["type"] == bound_to
        assert listed[0]["is_current"] is True
        assert result.data["total"] == 1
        assert str(other.id) not in result.content
        assert other.name not in result.content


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

    def test_list_api_keys_never_shows_a_full_key_or_secret(self, tool_context):
        import json

        from accounts.models.user import OrgApiKey

        key = OrgApiKey.no_workspace_objects.create(
            name=f"masked-{uuid.uuid4().hex[:6]}",
            organization=tool_context.organization,
            workspace=tool_context.workspace,
            type="user",
            user=tool_context.user,
        )

        result = run_tool("list_api_keys", {}, tool_context)

        assert not result.is_error, result.content
        assert str(key.id) in result.content
        shown = result.content + json.dumps(result.data, default=str)
        assert key.api_key not in shown
        assert key.secret_key not in shown

    @pytest.mark.parametrize("role_name", ["VIEWER", "SEATLESS_MEMBER"])
    def test_non_admin_roles_cannot_list_api_keys(self, tool_context, role_name):
        from accounts.tests.test_rbac_regressions import _make_workspace_user
        from ai_tools.base import ToolContext
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        is_seatless = role_name == "SEATLESS_MEMBER"
        level = Level.MEMBER if is_seatless else Level.VIEWER
        ws_role = (
            OrganizationRoles.WORKSPACE_MEMBER
            if is_seatless
            else OrganizationRoles.WORKSPACE_VIEWER
        )
        ws_level = Level.WORKSPACE_MEMBER if is_seatless else Level.WORKSPACE_VIEWER
        actor = _make_workspace_user(
            tool_context.organization,
            tool_context.workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=level,
            ws_role=ws_role,
            ws_level=ws_level,
            prefix=f"tool-{role_name.lower()}",
        )
        ctx = ToolContext(
            user=actor,
            organization=tool_context.organization,
            workspace=None if is_seatless else tool_context.workspace,
            support_session=False,
        )

        result = run_tool("list_api_keys", {}, ctx)

        assert result.is_error
        assert result.error_code == "PERMISSION_DENIED"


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
        support_session=False,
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

TARGET_OWNER_TOOLS = [
    "update_user_role",
    "remove_user",
    "deactivate_user",
    "add_workspace_member",
]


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
    "tool_name",
    [
        "revoke_api_key",
        "update_user_role",
        "remove_user",
        "deactivate_user",
        "add_workspace_member",
        "invite_users",
    ],
)
def test_a_context_that_does_not_say_is_refused_by_member_and_key_tools(
    tool_context, tool_name
):
    import dataclasses

    params_for = dict(USER_WRITE_TOOLS)[tool_name]
    target = _member_in_the_organization(tool_context)
    params = params_for(tool_context, target)
    unknown = dataclasses.replace(tool_context, support_session=None)
    before = _members_and_keys(tool_context.organization)

    refused = run_tool(tool_name, params, unknown)

    assert refused.is_error, refused.content
    assert refused.error_code == "PERMISSION_DENIED", refused.content
    assert _members_and_keys(tool_context.organization) == before


def _members_and_keys(organization):
    """Everything the member, role, invite, seat and key tools write, as plain
    values, so a refused call can be shown to have changed none of it."""
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import OrgApiKey, User
    from accounts.models.workspace import WorkspaceMembership

    return {
        "users": sorted(User.objects.values_list("id", "is_active"), key=str),
        "org_members": sorted(
            OrganizationMembership.no_workspace_objects.filter(
                organization=organization
            ).values_list("user_id", "role", "level", "is_active"),
            key=str,
        ),
        "seats": sorted(
            WorkspaceMembership.no_workspace_objects.filter(
                workspace__organization=organization
            ).values_list("user_id", "workspace_id", "role", "is_active"),
            key=str,
        ),
        "invites": OrganizationInvite._base_manager.filter(
            organization=organization
        ).count(),
        "keys": sorted(
            OrgApiKey.no_workspace_objects.filter(
                organization=organization
            ).values_list("id", "enabled"),
            key=str,
        ),
    }


@pytest.mark.parametrize(
    "tool_name",
    [
        "revoke_api_key",
        "update_user_role",
        "remove_user",
        "deactivate_user",
        "add_workspace_member",
        "invite_users",
    ],
)
def test_a_support_session_cannot_change_members_roles_or_keys_through_the_assistant(
    tool_context, tool_name
):
    import dataclasses

    params_for = dict(USER_WRITE_TOOLS)[tool_name]
    target = _member_in_the_organization(tool_context)
    params = params_for(tool_context, target)
    support = dataclasses.replace(tool_context, support_session=True)
    before = _members_and_keys(tool_context.organization)

    refused = run_tool(tool_name, params, support)

    assert refused.is_error, refused.content
    assert refused.error_code == "PERMISSION_DENIED", refused.content
    assert "support" in refused.content
    assert _members_and_keys(tool_context.organization) == before


@pytest.mark.parametrize(
    "tool_name",
    [
        "revoke_api_key",
        "update_user_role",
        "remove_user",
        "deactivate_user",
        "add_workspace_member",
        "invite_users",
    ],
)
def test_the_same_tools_still_work_without_a_support_session(tool_context, tool_name):
    params_for = dict(USER_WRITE_TOOLS)[tool_name]
    target = _member_in_the_organization(tool_context)

    result = run_tool(tool_name, params_for(tool_context, target), tool_context)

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
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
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
    assert User.objects.filter(email=email).exists() is allowed
    invite = OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=email
    ).first()
    if allowed:
        assert invite is not None
        assert (invite.status, invite.level, invite.invited_by_id) == (
            InviteStatus.PENDING,
            Level.STRING_TO_LEVEL[invited_role],
            actor.user.id,
        )
        assert [r["status"] for r in result.data["results"]] == ["pending"]
        assert result.data["results"][0]["organization_role"] == invited_role
    else:
        assert "role above your own" in result.content
        assert invite is None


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
        organization=tool_context.organization, target_email__iexact=user.email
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
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User
    from tfc.constants.levels import Level

    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": role}, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    new_user = User.objects.get(email=email)
    assert (new_user.is_active, new_user.has_usable_password()) == (False, False)
    assert new_user.organization_id == tool_context.organization.id
    assert not _has_active_access(new_user, tool_context.organization)
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=email
    )
    assert (invite.status, invite.level, invite.accepted_by_id) == (
        InviteStatus.PENDING,
        Level.STRING_TO_LEVEL[org_role],
        None,
    )
    assert invite.workspace_access == [
        {
            "workspace_id": str(tool_context.workspace.id),
            "level": Level.STRING_TO_LEVEL[ws_role],
        }
    ]
    invite.accept(new_user)
    _assert_invited_as(tool_context, new_user, org_role=org_role, ws_role=ws_role)


@pytest.mark.parametrize("prefix", ["no-membership", "No-Membership"])
def test_an_invite_through_the_assistant_makes_a_user_without_a_membership_a_member(
    tool_context, prefix
):
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    existing = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="No Membership",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    assert _org_membership_of(existing, tool_context.organization) is None
    email = existing.email.lower()

    result = run_tool(
        "invite_users", {"emails": [email], "role": "Member"}, tool_context
    )

    assert User.objects.get(email__iexact=email).pk == existing.pk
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

    result = run_tool("invite_users", {"emails": [account.email], "role": role}, actor)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    _assert_invited_as(tool_context, account, org_role=org_role, ws_role=ws_role)
    membership = _org_membership_of(account, tool_context.organization)
    assert membership.invited_by_id == actor.user.id


@pytest.mark.parametrize("prefix", ["turned-off", "Turned-Off"])
def test_an_invite_through_the_assistant_leaves_a_deactivated_account_off(
    tool_context, prefix, mocker
):
    from django.db.models.query import QuerySet

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles
    from tfc.utils.error_codes import get_error_message

    account = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Turned Off",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    account.is_active = False
    account.save()
    assert account.is_deactivated
    email = account.email.lower()
    # Refused before any invite is written for the address, not by a later
    # check that rolls the write back.
    written = []
    get_or_create = QuerySet.get_or_create

    def record_invite_writes(queryset, *args, **kwargs):
        if queryset.model is OrganizationInvite:
            written.append(kwargs.get("target_email"))
        return get_or_create(queryset, *args, **kwargs)

    mocker.patch.object(QuerySet, "get_or_create", record_invite_writes)
    result = run_tool(
        "invite_users", {"emails": [email], "role": "Member"}, tool_context
    )

    assert written == []
    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": email, "error": get_error_message("CANNOT_INVITE_ADDRESS")}
    ]
    assert User.objects.get(email__iexact=email).pk == account.pk
    assert _org_membership_of(account, tool_context.organization) is None
    assert not OrganizationInvite.objects.filter(target_email__iexact=email).exists()
    account.refresh_from_db()
    assert account.is_active is False


@pytest.mark.parametrize("by", ["staff", "organization"])
def test_an_invite_through_the_assistant_refuses_a_turned_off_fallback_only_account(
    tool_context, by, mocker
):
    from django.db.models.query import QuerySet

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.user import DEACTIVATION_SOURCE_STAFF, User
    from tfc.constants.roles import OrganizationRoles
    from tfc.utils.error_codes import get_error_message

    account = User.objects.create_user(
        email=f"fallback-only-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Fallback Only",
        organization=tool_context.organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )
    source = (
        DEACTIVATION_SOURCE_STAFF
        if by == "staff"
        else str(tool_context.organization.id)
    )
    User._base_manager.filter(pk=account.pk).update(
        activated_at=None, deactivation_source=source
    )
    account.refresh_from_db()
    # Active before activation was recorded: an organization and no inviter is
    # the only proof it was ever on.
    assert account.invited_by_id is None
    assert account.activated_at is None
    assert account.is_deactivated
    email = account.email.lower()
    # Refused before any invite is written for the address, not by a later
    # check that rolls the write back.
    written = []
    get_or_create = QuerySet.get_or_create

    def record_invite_writes(queryset, *args, **kwargs):
        if queryset.model is OrganizationInvite:
            written.append(kwargs.get("target_email"))
        return get_or_create(queryset, *args, **kwargs)

    mocker.patch.object(QuerySet, "get_or_create", record_invite_writes)
    result = run_tool(
        "invite_users", {"emails": [email], "role": "Member"}, tool_context
    )

    assert written == []
    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": email, "error": get_error_message("CANNOT_INVITE_ADDRESS")}
    ]
    assert not OrganizationInvite.objects.filter(target_email__iexact=email).exists()
    account.refresh_from_db()
    assert account.is_active is False
    assert account.deactivation_source == source


@pytest.mark.parametrize("home", ["foreign", "none"])
@pytest.mark.parametrize("active", [True, False])
def test_an_invite_writes_a_pending_invite_for_an_account_not_homed_here(
    tool_context, home, active
):
    from accounts.models.organization import Organization
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User

    other = Organization.objects.create(name="Other Org") if home == "foreign" else None
    account = User.objects.create_user(
        email=f"Invitee-{uuid.uuid4().hex[:8]}@example.com",
        name="Invitee",
        organization=other,
        is_active=active,
    )
    if other is None:
        # Saving an account with no organization stamps the request's
        # organization on it, so clear it the way a signup still waiting for
        # activation leaves it.
        User.objects.filter(pk=account.pk).update(organization=None)
        account.refresh_from_db()
        assert account.organization_id is None
    email = account.email.lower()

    result = run_tool("invite_users", {"emails": [email]}, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [(r["email"], r["status"]) for r in result.data["results"]] == [
        (email, "pending")
    ]
    assert User.objects.get(email__iexact=email).pk == account.pk
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email__iexact=email
    )
    assert (invite.status, invite.accepted_by_id) == (InviteStatus.PENDING, None)
    assert _org_membership_of(account, tool_context.organization) is None
    account.refresh_from_db()
    assert account.organization_id == (other.id if other else None)
    assert account.is_active is active


@pytest.mark.parametrize("exact_match", [False, True])
def test_an_invite_refuses_only_the_ambiguous_address(tool_context, exact_match):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User
    from tfc.utils.error_codes import get_error_message

    email = f"member-{uuid.uuid4().hex[:8]}@example.com"
    exact, twin = [
        User.objects.create_user(
            email=spelling,
            name="Member",
            organization=tool_context.organization,
            organization_role="Member",
        )
        for spelling in (email.capitalize(), email)
    ]
    other = f"new-{uuid.uuid4().hex[:8]}@example.com"
    submitted = exact.email if exact_match else email.upper()
    result = run_tool("invite_users", {"emails": [submitted, other]}, tool_context)

    assert result.data["errors"] == [
        {"email": email, "error": get_error_message("CANNOT_INVITE_ADDRESS")}
    ]
    assert [(r["email"], r["status"]) for r in result.data["results"]] == [
        (other, "pending")
    ]
    assert User.objects.filter(email__iexact=email).count() == 2
    assert User.objects.get(email__iexact=other).is_active is False
    assert not OrganizationInvite.objects.filter(target_email__iexact=email).exists()
    other_invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email__iexact=other
    )
    assert other_invite.status == InviteStatus.PENDING
    assert _org_membership_of(exact, tool_context.organization) is None
    assert _org_membership_of(twin, tool_context.organization) is None


def test_the_address_re_read_uses_the_locking_database_after_the_lock(
    tool_context, mocker
):
    from django.db import connection, router, transaction
    from django.test.utils import CaptureQueriesContext

    from accounts.models.user import User
    from ai_tools.tools.users.invite_users import _locked_account_for_address

    account = _legacy_account(tool_context, "Member")
    route_read = router.db_for_read

    def users_read_elsewhere(model, **hints):
        # A read routed by the router would fail on this unknown alias.
        if model is User:
            return "replica-probe"
        return route_read(model, **hints)

    mocker.patch.object(router, "db_for_read", users_read_elsewhere)
    with transaction.atomic(), CaptureQueriesContext(connection) as queries:
        found = _locked_account_for_address(
            account.email.upper(), tool_context.organization
        )

    assert found == account
    user_reads = [q["sql"] for q in queries if 'FROM "accounts_user"' in q["sql"]]
    assert len(user_reads) == 2, user_reads
    locking, re_read = user_reads
    assert "FOR NO KEY UPDATE" in locking
    assert 'ORDER BY "accounts_user"."id" ASC' in locking
    assert "FOR " not in re_read


@pytest.mark.parametrize("existing", [False, True])
def test_an_invite_refuses_an_address_with_a_new_match_after_locking(
    tool_context, mocker, existing
):
    from django.db import connection
    from django.db.models.query import QuerySet
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.user import User
    from tfc.utils.error_codes import get_error_message

    account = _legacy_account(tool_context, "Member") if existing else None
    email = account.email if account else f"new-{uuid.uuid4().hex[:8]}@example.com"
    values_list = QuerySet.values_list

    def with_extra_id(queryset, *fields, **kwargs):
        values = values_list(queryset, *fields, **kwargs)
        if queryset.model is User and fields == ("pk",) and kwargs.get("flat"):
            return [*values, uuid.uuid4()]
        return values

    mocker.patch.object(QuerySet, "values_list", with_extra_id)
    with CaptureQueriesContext(connection) as queries:
        result = run_tool("invite_users", {"emails": [email]}, tool_context)

    # Refuse before writing, not just by rolling back a write afterward.
    assert not any(q["sql"].startswith(("INSERT", "UPDATE")) for q in queries)
    assert result.data["results"] == [], result.content
    # A second match makes the address ambiguous; a first one is a change.
    expected = (
        get_error_message("CANNOT_INVITE_ADDRESS")
        if existing
        else "Account changed during the request; retry."
    )
    assert result.data["errors"] == [{"email": email, "error": expected}]
    assert User.objects.filter(email__iexact=email).count() == int(existing)
    assert not OrganizationInvite.objects.filter(target_email__iexact=email).exists()
    if account:
        assert _org_membership_of(account, tool_context.organization) is None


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
    # The result reports what was written, not what was asked for.
    [reported] = result.data["results"]
    assert reported["organization_role"] == "Admin"
    assert {
        (seat["workspace"], seat["role"]) for seat in reported["workspace_roles"]
    } == {
        (first.name, "workspace_admin"),
        (second.name, "workspace_admin"),
        (tool_context.workspace.name, "workspace_member"),
    }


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
    # The result reports the seat kept, not the level the request named.
    [reported] = result.data["results"]
    assert {
        (seat["workspace"], seat["role"]) for seat in reported["workspace_roles"]
    } == {
        (tool_context.workspace.name, "workspace_admin"),
        (other.name, "workspace_member"),
    }


def test_an_admins_change_to_another_inviters_pending_invite_records_the_admin(
    tool_context,
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, "Admin")
    member = _member_in_the_organization(tool_context)
    other = _another_workspace(tool_context)
    # Sent by the Owner: Member, with a workspace member seat in another
    # workspace, all below the Admin, so the Admin may change it.
    pending = _pending_invite_for(
        tool_context,
        member,
        level=Level.MEMBER,
        seats=[(other, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )

    result = run_tool("invite_users", {"emails": [member.email]}, actor)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    pending.refresh_from_db()
    assert pending.status == InviteStatus.ACCEPTED
    assert OrganizationInvite.objects.filter(target_email=member.email).count() == 1
    # The invite the Admin rewrote names the Admin as its inviter, and so do
    # the membership and the seats its accept wrote.
    assert pending.invited_by_id == actor.user.id
    membership = _org_membership_of(member, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, True)
    assert membership.invited_by_id == actor.user.id
    seats = {
        seat.workspace_id: (seat.level, seat.is_active, seat.invited_by_id)
        for seat in WorkspaceMembership._base_manager.filter(user=member)
    }
    assert seats == {
        tool_context.workspace.id: (Level.WORKSPACE_MEMBER, True, actor.user.id),
        other.id: (Level.WORKSPACE_MEMBER, True, actor.user.id),
    }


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
    # The pending invite is inserted empty, after the account lock, and
    # later updated with the level read; that update is the write checked
    # here.
    invite_writes = [
        i for i, sql in enumerate(sqls) if invites in sql and sql.startswith("UPDATE")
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


def test_an_invite_locks_the_account_then_the_pending_invite_then_the_membership(
    tool_context, mocker
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from accounts.services import organization_access
    from tfc.constants.levels import Level

    member = _member_in_the_organization(tool_context)
    _pending_invite_for(
        tool_context,
        member,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )
    invites = f'"{OrganizationInvite._meta.db_table}"'
    users = f'"{User._meta.db_table}"'
    memberships = f'"{OrganizationMembership._meta.db_table}"'
    seats = f'"{WorkspaceMembership._meta.db_table}"'
    read_level = organization_access.membership_level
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

    def row_locks(table, clause):
        return [
            i
            for i, sql in enumerate(sqls)
            if table in sql and sql.startswith("SELECT") and clause in sql
        ]

    invite_locks = row_locks(invites, "FOR UPDATE")
    user_locks = row_locks(users, "FOR NO KEY UPDATE")
    membership_locks = row_locks(memberships, "FOR UPDATE")
    seat_locks = row_locks(seats, "FOR UPDATE")
    assert invite_locks, sqls
    assert user_locks, sqls
    assert membership_locks, sqls
    assert seat_locks, sqls
    assert level_reads, sqls
    # The account first, as the role tool, the role service, Reactivate,
    # Deactivate and the invite link's accept take it, so this tool and
    # those meet on the account row. Then the pending invite before the
    # membership, as a Members page invite takes them.
    assert user_locks[0] < invite_locks[0], sqls
    assert invite_locks[0] < membership_locks[0], sqls
    # The workspace seats after the membership, and all of them before any
    # level is read from them.
    assert membership_locks[0] < seat_locks[0], sqls
    assert seat_locks[0] < level_reads[0], sqls


def test_an_invite_with_none_pending_locks_the_account_then_writes_the_invite(
    tool_context, mocker
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from accounts.services import organization_access
    from tfc.constants.levels import Level

    member = _member_in_the_organization(tool_context)
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    ).exists()
    invites = f'"{OrganizationInvite._meta.db_table}"'
    users = f'"{User._meta.db_table}"'
    memberships = f'"{OrganizationMembership._meta.db_table}"'
    seats = f'"{WorkspaceMembership._meta.db_table}"'
    read_level = organization_access.membership_level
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

    def indexes(table, start, clause=""):
        return [
            i
            for i, sql in enumerate(sqls)
            if table in sql and sql.startswith(start) and clause in sql
        ]

    invite_locks = indexes(invites, "SELECT", "FOR UPDATE")
    invite_inserts = indexes(invites, "INSERT")
    user_locks = indexes(users, "SELECT", "FOR NO KEY UPDATE")
    membership_locks = indexes(memberships, "SELECT", "FOR UPDATE")
    seat_locks = indexes(seats, "SELECT", "FOR UPDATE")
    membership_writes = indexes(memberships, ("INSERT", "UPDATE"))
    assert invite_locks, sqls
    assert invite_inserts, sqls
    assert user_locks, sqls
    assert membership_locks, sqls
    assert seat_locks, sqls
    assert membership_writes, sqls
    assert level_reads, sqls
    # With an account and no invite pending, the account is still locked
    # first, then the invite is looked up and written, before anything of
    # the membership is taken, as a Members page invite writes them: the
    # invite, then the membership.
    assert user_locks[0] < invite_locks[0], sqls
    assert invite_locks[0] < invite_inserts[0], sqls
    assert invite_inserts[0] < membership_locks[0], sqls
    assert invite_inserts[0] < membership_writes[0], sqls
    assert membership_locks[0] < seat_locks[0], sqls
    assert seat_locks[0] < level_reads[0], sqls
    # One invite row only, the one written first, now carrying what was
    # accepted.
    [invite] = OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    )
    assert (invite.status, invite.level, invite.accepted_by_id) == (
        InviteStatus.ACCEPTED,
        Level.MEMBER,
        member.id,
    )
    assert invite.workspace_access == [
        {
            "workspace_id": str(tool_context.workspace.id),
            "level": Level.WORKSPACE_MEMBER,
        }
    ]


def test_an_invite_for_a_new_address_writes_the_invite_then_a_waiting_account(
    tool_context,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    email = f"new-{uuid.uuid4().hex[:8]}@example.com"
    assert not User.objects.filter(email=email).exists()
    invites = f'"{OrganizationInvite._meta.db_table}"'
    users = f'"{User._meta.db_table}"'
    memberships = f'"{OrganizationMembership._meta.db_table}"'
    seats = f'"{WorkspaceMembership._meta.db_table}"'

    with CaptureQueriesContext(connection) as queries:
        result = run_tool("invite_users", {"emails": [email]}, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    sqls = [q["sql"] for q in queries.captured_queries]

    def indexes(table, start, clause=""):
        return [
            i
            for i, sql in enumerate(sqls)
            if table in sql and sql.startswith(start) and clause in sql
        ]

    invite_locks = indexes(invites, "SELECT", "FOR UPDATE")
    invite_inserts = indexes(invites, "INSERT")
    user_inserts = indexes(users, "INSERT")
    user_locks = indexes(users, "SELECT", "FOR NO KEY UPDATE")
    membership_locks = indexes(memberships, "SELECT", "FOR UPDATE")
    seat_locks = indexes(seats, "SELECT", "FOR UPDATE")
    assert invite_locks, sqls
    assert invite_inserts, sqls
    assert user_locks, sqls
    assert len(user_inserts) == 1, sqls
    # Inviter membership is locked in canonical order after the invite row to
    # guard against concurrent demotion. The new account comes last, once
    # nothing can refuse the address, with a membership that waits and no seat.
    assert membership_locks, sqls
    assert not seat_locks, sqls
    assert (
        user_locks[0]
        < invite_locks[0]
        < invite_inserts[0]
        < membership_locks[0]
        < user_inserts[0]
    ), sqls
    account = User.objects.get(email=email)
    assert (account.is_active, account.invited_by_id) == (False, tool_context.user.id)
    membership = _org_membership_of(account, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, False)
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=email
    )
    assert (invite.status, invite.accepted_by_id) == (InviteStatus.PENDING, None)


def test_a_second_invite_for_a_new_address_keeps_its_level(tool_context):
    """The account the first run makes has no active membership; its unset
    organization_role reads as Owner, which must never reach the invite."""
    from accounts.models.organization_invite import OrganizationInvite
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    email = f"new-{uuid.uuid4().hex[:8]}@example.com"

    for _ in range(2):
        result = run_tool("invite_users", {"emails": [email]}, actor)
        assert result.data["errors"] == [], result.content
        assert [r["status"] for r in result.data["results"]] == ["pending"]
        invite = OrganizationInvite.objects.get(
            organization=tool_context.organization, target_email=email
        )
        assert invite.level == Level.MEMBER


def test_an_admin_repeats_their_own_expired_admin_invite_for_a_new_address(
    tool_context, mocker
):
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User
    from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    email = f"new-{uuid.uuid4().hex[:8]}@example.com"
    params = {"emails": [email], "role": "Admin"}
    first = run_tool("invite_users", params, actor)
    assert first.data["errors"] == [], first.content
    account = User.objects.get(email=email)
    membership = _org_membership_of(account, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.ADMIN, False)
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=email
    )
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 1)
    )
    invite.refresh_from_db()
    assert invite.is_expired
    send.reset_mock()

    # Never accepted, so not a removed Admin: the invite is sent again.
    second = run_tool("invite_users", params, actor)

    assert second.data["errors"] == [], second.content
    assert [r["status"] for r in second.data["results"]] == ["pending"]
    invite.refresh_from_db()
    assert not invite.is_expired
    assert (invite.status, invite.level) == (InviteStatus.PENDING, Level.ADMIN)
    send.assert_called_once_with(email, tool_context.organization, actor.user)
    assert not _has_active_access(account, tool_context.organization)


def test_an_invite_takes_as_many_addresses_as_the_members_page(tool_context):
    from accounts.serializers.rbac import InviteCreateSerializer
    from ai_tools.tools.users.invite_users import InviteUsersInput

    limit = InviteCreateSerializer().fields["emails"].max_length
    emails = [f"bulk-{i}@example.com" for i in range(limit + 1)]
    before = _members_and_keys(tool_context.organization)

    refused = run_tool("invite_users", {"emails": emails}, tool_context)

    assert refused.is_error, refused.content
    assert refused.error_code == "VALIDATION_ERROR", refused.content
    assert f"at most {limit} per call" in refused.content
    assert _members_and_keys(tool_context.organization) == before
    assert len(InviteUsersInput(emails=emails[:limit]).emails) == limit


def _miss_account_lookups(mocker, email, *, times, queries=None):
    """The invite tool's account lookup for ``email`` misses its first
    ``times`` calls, as a read made before another request's account insert
    commits does; every other lookup is the real one. Returns the list the
    patch fills, one entry per lookup of ``email``: the number of queries
    ``queries`` had captured before it, or None without ``queries``."""
    from ai_tools.tools.users import invite_users

    real_lookup = invite_users._locked_account_for_address
    lookups = []

    def lookup(address, organization, **kwargs):
        if address == email:
            lookups.append(None if queries is None else len(queries.captured_queries))
            if len(lookups) <= times:
                return None
        return real_lookup(address, organization, **kwargs)

    mocker.patch.object(invite_users, "_locked_account_for_address", side_effect=lookup)
    return lookups


class _DriverError(Exception):
    """A driver error carrying its SQLSTATE as ``pgcode`` only, as psycopg2's
    errors do."""


def _driver_error(message, pgcode):
    cause = _DriverError(message)
    cause.pgcode = pgcode
    return cause


def _integrity_error(cause, message):
    """An IntegrityError as Django raises it, wrapping the driver's error
    as ``__cause__``."""
    from django.db import IntegrityError

    error = IntegrityError(message)
    error.__cause__ = cause
    return error


def _unique_violation(message):
    return _integrity_error(_driver_error(message, "23505"), message)


def _fail_invite_writes(mocker, error, *, times=None):
    """Raise ``error`` from ``persist_pending_org_invite`` on its first
    ``times`` calls (or every call when ``times`` is None)."""
    from accounts import utils as accounts_utils

    real_persist = accounts_utils.persist_pending_org_invite
    calls = []

    def persist(*args, **kwargs):
        calls.append(None)
        if times is None or len(calls) <= times:
            raise error
        return real_persist(*args, **kwargs)

    return mocker.patch.object(
        accounts_utils, "persist_pending_org_invite", side_effect=persist
    )


def test_an_invite_retries_an_address_whose_account_appeared_meanwhile(
    tool_context, mocker
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership

    # The first attempt misses the account and hits a unique-key error
    # (SQLSTATE 23505) on the invite write; it rolls back and retries, then
    # finds the account and takes the existing-account lock order.
    member = _member_in_the_organization(tool_context)
    users = f'"{User._meta.db_table}"'
    invites = f'"{OrganizationInvite._meta.db_table}"'
    tables = {
        users: "account",
        invites: "invite",
        f'"{OrganizationMembership._meta.db_table}"': "membership",
        f'"{WorkspaceMembership._meta.db_table}"': "seat",
    }
    _fail_invite_writes(
        mocker,
        _unique_violation(f"duplicate key value ({member.email})"),
        times=1,
    )

    with CaptureQueriesContext(connection) as queries:
        starts = _miss_account_lookups(mocker, member.email, times=1, queries=queries)
        result = run_tool(
            "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
        )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert "IntegrityError" not in result.content
    assert "duplicate key" not in result.content
    # Two attempts: the first missed the account and rolled back its invite
    # write; the retry found the account and took the existing-account path.
    assert len(starts) == 2, starts
    sqls = [q["sql"] for q in queries.captured_queries]
    first, retry = sqls[starts[0] : starts[1]], sqls[starts[1] :]
    assert any(sql.startswith("INSERT") and invites in sql for sql in first), first
    assert not any(sql.startswith("INSERT") and users in sql for sql in first)
    assert not any(sql.startswith("INSERT") and users in sql for sql in retry)
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    # The retry locks the account first, then the invite, the membership and
    # the seats: no account lock taken after the invite's.
    order = _first_lock_order(retry, tables)
    assert order == ["account", "invite", "membership", "seat"], retry
    assert User.objects.filter(email=member.email).count() == 1
    # The invite the first attempt wrote was rolled back with it: one invite
    # for the address, the retry's, accepted by the account.
    [invite] = OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    )
    assert (invite.status, invite.accepted_by_id) == (
        InviteStatus.ACCEPTED,
        member.id,
    )


# The invite tool's report for an address whose second attempt also fails on
# a unique key or a deadlock. It promises nothing about trying again.
_CONFLICT_MESSAGE = (
    "This address could not be invited because it conflicts with an existing "
    "account or invite."
)


def test_an_invite_reports_a_second_unique_key_failure_without_the_db_text(
    tool_context, mocker
):
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.user import User

    member = _member_in_the_organization(tool_context)
    # Both attempts miss the account and fail on a unique-key violation.
    lookups = _miss_account_lookups(mocker, member.email, times=2)
    error = _unique_violation(f"duplicate key value ({member.email})")
    _fail_invite_writes(mocker, error)

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    assert len(lookups) == 2, lookups
    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": member.email, "error": _CONFLICT_MESSAGE}
    ], result.content
    assert "IntegrityError" not in result.content
    assert "duplicate key" not in result.content
    assert User.objects.filter(email=member.email).count() == 1
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    ).exists()


def _psycopg_deadlock():
    """psycopg 3's own deadlock error, whose SQLSTATE ``sqlstate`` holds."""
    from psycopg import errors

    return errors.DeadlockDetected("deadlock detected")


def _pgcode_only_deadlock():
    return _driver_error("deadlock detected", "40P01")


_STATEMENT_TIMEOUT = "canceling statement due to statement timeout"


def _operational_error(cause, message="deadlock detected"):
    """An OperationalError as Django raises it, wrapping the driver's error
    as ``__cause__`` (none when ``cause`` is None)."""
    from django.db import OperationalError

    error = OperationalError(message)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "make_cause",
    [_psycopg_deadlock, _pgcode_only_deadlock],
    ids=["psycopg-sqlstate", "pgcode-only"],
)
def test_an_invite_retries_an_address_after_a_deadlock(
    tool_context, mocker, make_cause
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User

    # The database failed the first attempt on a deadlock, rolled back, and
    # the retry found the account and succeeded.
    member = _member_in_the_organization(tool_context)
    lookups = _miss_account_lookups(mocker, member.email, times=1)
    writes = _fail_invite_writes(mocker, _operational_error(make_cause()), times=1)

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert "deadlock" not in result.content.lower()
    assert len(lookups) == 2, lookups
    assert writes.call_count == 2
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    assert User.objects.filter(email=member.email).count() == 1
    [invite] = OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    )
    assert (invite.status, invite.accepted_by_id) == (
        InviteStatus.ACCEPTED,
        member.id,
    )


def test_an_invite_reports_a_second_deadlock_without_the_db_text(tool_context, mocker):
    from accounts.models.organization_invite import OrganizationInvite

    member = _member_in_the_organization(tool_context)
    # Both attempts fail on a deadlock.
    lookups = _miss_account_lookups(mocker, member.email, times=2)
    writes = _fail_invite_writes(mocker, _operational_error(_psycopg_deadlock()))

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    assert len(lookups) == 2, lookups
    assert writes.call_count == 2
    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": member.email, "error": _CONFLICT_MESSAGE}
    ], result.content
    assert "deadlock" not in result.content.lower()
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    ).exists()


@pytest.mark.parametrize(
    "make_cause",
    [lambda: _driver_error(_STATEMENT_TIMEOUT, "57014"), lambda: None],
    ids=["other-sqlstate", "no-cause"],
)
def test_an_invite_does_not_retry_another_operational_error(
    tool_context, mocker, make_cause
):
    from accounts.models.organization_invite import OrganizationInvite

    # The first attempt fails with an OperationalError that is not a
    # deadlock: a cancelled query (SQLSTATE 57014), or one with no driver
    # error at all.
    member = _member_in_the_organization(tool_context)
    lookups = _miss_account_lookups(mocker, member.email, times=1)
    error = _operational_error(make_cause(), _STATEMENT_TIMEOUT)
    writes = _fail_invite_writes(mocker, error)

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    # One attempt only, reported with the error's own text, as before.
    assert len(lookups) == 1, lookups
    assert writes.call_count == 1
    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": member.email, "error": _STATEMENT_TIMEOUT}
    ], result.content
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    ).exists()


_FOREIGN_KEY_VIOLATION = "insert or update violates foreign key constraint"
_NOT_NULL_VIOLATION = "null value in column violates not-null constraint"


_FAILED_MESSAGE = "This address could not be invited because of a database error."


@pytest.mark.parametrize(
    ("pgcode", "message"),
    [("23503", _FOREIGN_KEY_VIOLATION), ("23502", _NOT_NULL_VIOLATION)],
    ids=["foreign-key", "not-null"],
)
def test_an_invite_does_not_retry_another_integrity_error(
    tool_context, mocker, pgcode, message
):
    from accounts.models.organization_invite import OrganizationInvite

    # The first attempt fails on a foreign key (SQLSTATE 23503) or a NOT
    # NULL column (23502), not on a unique key: a fault, not another write's
    # conflict, which another attempt meets again.
    member = _member_in_the_organization(tool_context)
    lookups = _miss_account_lookups(mocker, member.email, times=1)
    error = _integrity_error(_driver_error(message, pgcode), message)
    writes = _fail_invite_writes(mocker, error)

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    # One attempt only, reported with a neutral message (the database's text
    # can hold the row being written), not as a conflict.
    assert len(lookups) == 1, lookups
    assert writes.call_count == 1
    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": member.email, "error": _FAILED_MESSAGE}
    ], result.content
    assert message not in result.content
    assert _CONFLICT_MESSAGE not in result.content
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    ).exists()


@pytest.mark.parametrize(
    ("deadlock", "expected"),
    [(False, ("IntegrityError", "23505")), (True, ("OperationalError", "40P01"))],
    ids=["unique-key", "deadlock"],
)
def test_an_invite_logs_a_second_failure_by_class_and_sqlstate_only(
    tool_context, mocker, caplog, deadlock, expected
):
    import logging

    # Both attempts fail: on a unique-key error whose driver text names the
    # address, or on a deadlock.
    member = _member_in_the_organization(tool_context)
    _miss_account_lookups(mocker, member.email, times=2)
    failure = (
        _operational_error(_psycopg_deadlock())
        if deadlock
        else _unique_violation(f"duplicate key value ({member.email})")
    )
    _fail_invite_writes(mocker, failure)
    logger_name = "ai_tools.tools.users.invite_users"
    caplog.set_level(logging.WARNING, logger=logger_name)

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert result.data["errors"] == [
        {"email": member.email, "error": _CONFLICT_MESSAGE}
    ], result.content
    # One record, for the final failure only: the error's class and
    # SQLSTATE, and neither the address nor the error itself.
    [record] = [r for r in caplog.records if r.name == logger_name]
    assert record.levelno == logging.WARNING
    assert record.args == expected
    message = record.getMessage()
    assert expected[0] in message and expected[1] in message, message
    assert member.email not in message
    assert record.exc_info is None


def test_an_invite_retried_as_its_block_ends_reports_one_row(tool_context, mocker):
    import contextlib

    from django.db import IntegrityError, transaction

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    # The first attempt runs to its end, its result row built, and then
    # fails with a unique-key error (SQLSTATE 23505, on the driver's error)
    # as its atomic block ends, as a failure raised when the block's
    # savepoint or transaction is ended would. That attempt is rolled back
    # and retried; only the retry's row is reported.
    member = _member_in_the_organization(tool_context)
    real_atomic = transaction.atomic
    depth = []
    ends = []

    @contextlib.contextmanager
    def failing_end(*args, **kwargs):
        depth.append(None)
        try:
            with real_atomic(*args, **kwargs):
                yield
                # Only the tool's own per-address block, the outermost one
                # entered through this patch, not the ones nested in it.
                if len(depth) == 1:
                    ends.append(None)
                    if len(ends) == 1:
                        cause = _driver_error("duplicate key value", "23505")
                        raise IntegrityError("duplicate key value") from cause
        finally:
            depth.pop()

    def atomic(*args, **kwargs):
        # A bare decorator use is handed to the real atomic unchanged.
        if args and callable(args[0]):
            return real_atomic(*args, **kwargs)
        return failing_end(*args, **kwargs)

    mocker.patch.object(transaction, "atomic", new=atomic)

    result = run_tool(
        "invite_users", {"emails": [member.email], "role": "Member"}, tool_context
    )

    assert not result.is_error, result.content
    assert len(ends) == 2, ends
    assert result.data["errors"] == [], result.content
    assert [r["email"] for r in result.data["results"]] == [member.email]
    assert [r["status"] for r in result.data["results"]] == ["existing"]
    [invite] = OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=member.email
    )
    assert (invite.status, invite.accepted_by_id) == (
        InviteStatus.ACCEPTED,
        member.id,
    )


def _first_lock_order(sqls, tables):
    """The names in ``tables`` (quoted table name to name), in the order a
    run first locks a row of each: a SELECT ... FOR UPDATE or FOR NO KEY
    UPDATE locks rows of the table named after OF, or else of its first FROM
    table, not of tables its subqueries only read; an UPDATE locks the rows
    it writes."""
    order = []
    for sql in sqls:
        locking_select = sql.startswith("SELECT") and (
            "FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql
        )
        if locking_select:
            of = sql.rfind("UPDATE OF ")
            if of >= 0:
                locked = sql[of + len("UPDATE OF ") :]
            else:
                locked = sql.split(" FROM ", 1)[1]
        elif sql.startswith("UPDATE"):
            locked = sql[len("UPDATE ") :]
        else:
            continue
        for table, name in tables.items():
            if locked.startswith(table) and name not in order:
                order.append(name)
    return order


def test_the_invite_and_role_tools_lock_an_account_and_its_invite_in_one_order(
    tool_context,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    tables = {
        f'"{User._meta.db_table}"': "account",
        f'"{OrganizationInvite._meta.db_table}"': "invite",
        f'"{OrganizationMembership._meta.db_table}"': "membership",
        f'"{WorkspaceMembership._meta.db_table}"': "seat",
    }
    # Two accounts here, each with a pending invite the Owner sent, so each
    # tool runs on an existing account with an invite to lock.
    invited, promoted = (
        _member_in_the_organization(tool_context),
        _member_in_the_organization(tool_context),
    )
    for account in (invited, promoted):
        _pending_invite_for(
            tool_context,
            account,
            level=Level.MEMBER,
            seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
            invited_by=tool_context.user,
        )

    with CaptureQueriesContext(connection) as invite_queries:
        invite_result = run_tool(
            "invite_users", {"emails": [invited.email], "role": "Member"}, tool_context
        )
    with CaptureQueriesContext(connection) as role_queries:
        role_result = run_tool(
            "update_user_role",
            {"user_id": str(promoted.id), "new_role": "Admin", "level": "org"},
            tool_context,
        )

    assert not invite_result.is_error, invite_result.content
    assert invite_result.data["errors"] == [], invite_result.content
    assert not role_result.is_error, role_result.content
    invite_sqls = [q["sql"] for q in invite_queries.captured_queries]
    role_sqls = [q["sql"] for q in role_queries.captured_queries]
    # Resolve the target under the account lock, not in an earlier unlocked
    # read: the role run's first read of the account table is the locking
    # one. It is scoped to this organization's membership and locks the
    # account row alone. Matched by shape, so it does not depend on whether
    # captured SQL carries the bound values.
    account_table = f'"{User._meta.db_table}"'
    account_reads = [
        sql
        for sql in role_sqls
        if sql.startswith("SELECT") and f"FROM {account_table}" in sql
    ]
    assert account_reads, role_sqls
    assert "FOR NO KEY UPDATE" in account_reads[0], account_reads
    assert f"FOR NO KEY UPDATE OF {account_table}" in account_reads[0], account_reads
    membership_table = f'"{OrganizationMembership._meta.db_table}"'
    assert membership_table in account_reads[0], account_reads
    invite_order = _first_lock_order(invite_sqls, tables)
    role_order = _first_lock_order(role_sqls, tables)
    # Both take the account first, then its pending invite, then the
    # membership, then the seats, so neither holds a row the other locks
    # first while waiting on one the other holds.
    assert invite_order == ["account", "invite", "membership", "seat"], invite_sqls
    assert role_order == ["account", "invite", "membership", "seat"], role_sqls
    assert invite_order == role_order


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
    # The Owner sent it; the Admin's run, which refreshed it, is now its
    # inviter.
    assert pending.invited_by_id == actor.user.id
    send.assert_called_once_with(account.email, tool_context.organization, actor.user)
    assert not _has_active_access(account, tool_context.organization)


def test_an_expired_pending_invite_above_the_inviter_is_not_refreshed(
    tool_context, mocker
):
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    # An active Member, so no removed-member rule applies: only the pending
    # invite rule can refuse.
    member = _member_in_the_organization(tool_context)
    other = _another_workspace(tool_context)
    # Sent by the Owner, for Admin, and expired since.
    pending = _pending_invite_for(
        tool_context,
        member,
        level=Level.ADMIN,
        seats=[(other, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    OrganizationInvite.objects.filter(pk=pending.pk).update(
        created_at=timezone.now() - timedelta(days=10)
    )
    pending.refresh_from_db()
    assert pending.is_expired
    before = (
        pending.created_at,
        pending.level,
        pending.workspace_access,
        pending.invited_by_id,
    )

    result = run_tool("invite_users", {"emails": [member.email]}, actor)

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [member.email]
    assert "Already invited" in result.data["errors"][0]["error"]
    pending.refresh_from_db()
    # Neither refreshed nor taken over: still expired, still the Owner's.
    assert pending.status == InviteStatus.PENDING
    assert pending.is_expired
    assert (
        pending.created_at,
        pending.level,
        pending.workspace_access,
        pending.invited_by_id,
    ) == before
    assert OrganizationInvite.objects.filter(target_email=member.email).count() == 1
    send.assert_not_called()
    membership = _org_membership_of(member, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, True)
    assert not WorkspaceMembership._base_manager.filter(
        user=member, workspace=other
    ).exists()


def _removed_member(tool_context, org_role):
    """A member removed from the organization whose account is still on, as
    removal leaves one active elsewhere: the membership and seat rows
    inactive, the membership at its last level."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    member = _member_in_the_organization(
        tool_context, legacy_role=org_role, level=Level.STRING_TO_LEVEL[org_role]
    )
    OrganizationMembership._base_manager.filter(
        user=member, organization=tool_context.organization
    ).update(is_active=False)
    WorkspaceMembership._base_manager.filter(user=member).update(is_active=False)
    member.refresh_from_db()
    assert member.is_active and not member.is_deactivated
    return member


@pytest.mark.parametrize(
    ("actor_role", "removed_role", "allowed"),
    [
        ("Admin", "Owner", False),
        # Reactivate's rule: an Admin is not above a removed Admin.
        ("Admin", "Admin", False),
        ("Admin", "Member", True),
        ("Owner", "Owner", True),
    ],
)
def test_an_invite_brings_back_a_removed_member_only_as_reactivate_would(
    tool_context, actor_role, removed_role, allowed
):
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, actor_role)
    removed = _removed_member(tool_context, removed_role)

    result = run_tool("invite_users", {"emails": [removed.email]}, actor)

    membership = _org_membership_of(removed, tool_context.organization)
    if allowed:
        # Invited again, and back only once the account accepts.
        assert result.data["errors"] == [], result.content
        assert [r["status"] for r in result.data["results"]] == ["pending"]
        assert not _has_active_access(removed, tool_context.organization)
        invite = OrganizationInvite.objects.get(
            organization=tool_context.organization, target_email=removed.email
        )
        invite.accept(removed)
        membership.refresh_from_db()
        assert membership.is_active
        return
    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [removed.email]
    assert "Reactivate on the Members page" in result.data["errors"][0]["error"]
    assert (membership.level, membership.is_active) == (
        Level.STRING_TO_LEVEL[removed_role],
        False,
    )
    assert not OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=removed.email
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=removed, is_active=True
    ).exists()


@pytest.mark.parametrize(
    ("actor_role", "removed_role"),
    [
        # Lower than before: an Admin comes back as Member.
        ("Owner", "Admin"),
        # Higher than before: a Viewer comes back as Member, which the
        # Admin could grant any new invitee.
        ("Admin", "Viewer"),
    ],
)
def test_a_removed_member_comes_back_at_the_invites_level(
    tool_context, actor_role, removed_role
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, actor_role)
    removed = _removed_member(tool_context, removed_role)

    # The default role, workspace member: organization Member.
    result = run_tool("invite_users", {"emails": [removed.email]}, actor)

    assert result.data["errors"] == [], result.content
    [reported] = result.data["results"]
    assert (reported["status"], reported["organization_role"]) == (
        "pending",
        "Member",
    )
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=removed.email
    )
    assert (invite.status, invite.level) == (InviteStatus.PENDING, Level.MEMBER)
    # Until the account accepts, the row stays inactive at its last level.
    membership = _org_membership_of(removed, tool_context.organization)
    assert (membership.level, membership.is_active) == (
        Level.STRING_TO_LEVEL[removed_role],
        False,
    )

    invite.accept(removed)

    # The membership Reactivate would restore is active again at the
    # invite's level, Member, not at the last level it held.
    membership.refresh_from_db()
    assert (membership.role, membership.level, membership.is_active) == (
        "Member",
        Level.MEMBER,
        True,
    )
    assert membership.invited_by_id == actor.user.id
    seat = WorkspaceMembership._base_manager.get(
        user=removed, workspace=tool_context.workspace
    )
    assert (seat.level, seat.is_active, seat.organization_membership_id) == (
        Level.WORKSPACE_MEMBER,
        True,
        membership.id,
    )
    invite.refresh_from_db()
    assert (invite.status, invite.level) == (InviteStatus.ACCEPTED, Level.MEMBER)


def _set_inactive_row(account, organization, org_role):
    """The account's inactive membership row here, at ``org_role``."""
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    # _base_manager sees every row, inactive ones included.
    OrganizationMembership._base_manager.update_or_create(
        user=account,
        organization=organization,
        defaults={
            "role": org_role,
            "level": Level.STRING_TO_LEVEL[org_role],
            "is_active": False,
        },
    )


@pytest.mark.parametrize(
    ("actor_role", "row_role", "allowed"),
    [
        ("Admin", "Admin", False),
        ("Admin", "Owner", False),
        ("Owner", "Owner", True),
    ],
)
def test_a_removed_account_not_yet_activated_comes_back_as_reactivate_would(
    tool_context, mocker, actor_role, row_role, allowed
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    accept = mocker.spy(OrganizationInvite, "accept")
    actor = _actor_at(tool_context, actor_role)
    account = _never_activated_invitee(tool_context)
    # Its membership row inactive at row_role, with no invite pending: not
    # waiting for an accept, so a removed member, though never activated.
    _set_inactive_row(account, tool_context.organization, row_role)

    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    accept.assert_not_called()
    account.refresh_from_db()
    assert account.is_active is False
    membership = _org_membership_of(account, tool_context.organization)
    assert (membership.level, membership.is_active) == (
        Level.STRING_TO_LEVEL[row_role],
        False,
    )
    invites = OrganizationInvite.objects.filter(
        organization=tool_context.organization, target_email=account.email
    )
    if allowed:
        assert result.data["errors"] == [], result.content
        assert [r["status"] for r in result.data["results"]] == ["pending"]
        assert [invite.status for invite in invites] == [InviteStatus.PENDING]
        send.assert_called_once_with(
            account.email, tool_context.organization, actor.user
        )
        return
    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [account.email]
    assert "Reactivate on the Members page" in result.data["errors"][0]["error"]
    # Nothing written: not even the invite the run writes first.
    assert not invites.exists()
    send.assert_not_called()


@pytest.mark.parametrize("expired", [False, True])
def test_an_inactive_row_waits_only_on_an_unexpired_pending_invite(
    tool_context, mocker, expired
):
    from datetime import timedelta

    from django.utils import timezone

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    # An active account with a legacy Admin role and an inactive membership
    # row here at Admin, and the Admin's own pending invite for Admin.
    account = _legacy_account(tool_context, "Admin")
    _set_inactive_row(account, tool_context.organization, "Admin")
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.ADMIN,
        seats=[(tool_context.workspace, Level.WORKSPACE_ADMIN)],
        invited_by=actor.user,
    )
    if expired:
        OrganizationInvite.objects.filter(pk=pending.pk).update(
            created_at=timezone.now() - timedelta(days=10)
        )
        pending.refresh_from_db()
        assert pending.is_expired
    before = (
        pending.created_at,
        pending.level,
        pending.workspace_access,
        pending.invited_by_id,
    )

    result = run_tool(
        "invite_users", {"emails": [account.email], "role": "Admin"}, actor
    )

    pending.refresh_from_db()
    membership = _org_membership_of(account, tool_context.organization)
    if not expired:
        # The row waits on the invite: the pending invite path, where the
        # Admin may change their own Admin invite. It names the account and
        # stays pending until the account accepts it.
        assert result.data["errors"] == [], result.content
        assert [r["status"] for r in result.data["results"]] == ["pending"]
        assert (pending.status, pending.level, pending.accepted_by_id) == (
            InviteStatus.PENDING,
            Level.ADMIN,
            account.id,
        )
        assert (membership.level, membership.is_active) == (Level.ADMIN, False)
        assert not _has_active_access(account, tool_context.organization)
        send.assert_called_once_with(
            account.email, tool_context.organization, actor.user, offer=pending
        )
        return
    # An expired invite cannot be accepted, so the row is a removed Admin,
    # which an Admin does not bring back. The invite is left as it was.
    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [account.email]
    assert "Reactivate on the Members page" in result.data["errors"][0]["error"]
    assert pending.status == InviteStatus.PENDING
    assert pending.is_expired
    assert (
        pending.created_at,
        pending.level,
        pending.workspace_access,
        pending.invited_by_id,
    ) == before
    assert (membership.level, membership.is_active) == (Level.ADMIN, False)
    send.assert_not_called()
    assert not _has_active_access(account, tool_context.organization)


def test_a_pending_invite_in_another_case_still_makes_the_row_wait(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    _set_inactive_row(account, tool_context.organization, "Admin")
    # The Admin's own invite for Admin, its address stored in another case.
    pending = OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=account.email.upper(),
        level=Level.ADMIN,
        workspace_access=[
            {
                "workspace_id": str(tool_context.workspace.id),
                "level": Level.WORKSPACE_ADMIN,
            }
        ],
        invited_by=actor.user,
    )
    assert pending.target_email != account.email

    result = run_tool(
        "invite_users", {"emails": [account.email], "role": "Admin"}, actor
    )

    # Found whatever its case, the invite makes the Admin row a waiting one,
    # so Reactivate's rule does not refuse the Admin. It is that invite the
    # run changes: no second pending invite is written in lower case.
    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    [invite] = OrganizationInvite.objects.filter(
        organization=tool_context.organization,
        target_email__iexact=account.email,
    )
    assert invite.pk == pending.pk
    assert (invite.status, invite.level, invite.target_email) == (
        InviteStatus.PENDING,
        Level.ADMIN,
        pending.target_email,
    )
    send.assert_called_once_with(account.email, tool_context.organization, actor.user)
    assert not _has_active_access(account, tool_context.organization)


def test_a_refused_invite_makes_no_account_for_an_address_without_one(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    other = _another_workspace(tool_context)
    email = f"gone-{uuid.uuid4().hex[:8]}@example.com"
    # Sent by the Owner on the Members page, for Admin; the account it made
    # has since been deleted outright.
    pending = OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=email,
        level=Level.ADMIN,
        workspace_access=[
            {"workspace_id": str(other.id), "level": Level.WORKSPACE_ADMIN}
        ],
        invited_by=tool_context.user,
    )
    before = (pending.level, pending.workspace_access, pending.invited_by_id)

    result = run_tool("invite_users", {"emails": [email]}, actor)

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [email]
    assert "Already invited" in result.data["errors"][0]["error"]
    # No active account is left behind for the refused address.
    assert not User.objects.filter(email=email).exists()
    pending.refresh_from_db()
    assert pending.status == InviteStatus.PENDING
    assert (pending.level, pending.workspace_access, pending.invited_by_id) == before
    send.assert_not_called()


@pytest.mark.parametrize("role", ["Admin", "workspace_admin"])
def test_an_admin_reruns_the_assistant_on_their_own_pending_invite(
    tool_context, mocker, role
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    first = run_tool("invite_users", {"emails": [account.email], "role": role}, actor)
    assert first.data["errors"] == [], first.content
    other = _another_workspace(tool_context)

    # The same Admin again, adding another workspace: their own invite, at
    # their own level (Admin) or with a seat at it (workspace admin).
    second = run_tool(
        "invite_users",
        {
            "emails": [account.email],
            "role": role,
            "workspace_ids": [str(other.id)],
        },
        actor,
    )

    assert second.data["errors"] == [], second.content
    assert [r["status"] for r in second.data["results"]] == ["pending"]
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization,
        target_email=account.email,
        status=InviteStatus.PENDING,
    )
    assert invite.level == (Level.ADMIN if role == "Admin" else Level.MEMBER)
    assert {
        entry["workspace_id"]: entry["level"] for entry in invite.workspace_access
    } == {
        str(tool_context.workspace.id): Level.WORKSPACE_ADMIN,
        str(other.id): Level.WORKSPACE_ADMIN,
    }
    assert invite.invited_by_id == actor.user.id
    assert send.call_count == 2
    assert not _has_active_access(account, tool_context.organization)


def test_an_admin_cannot_change_a_pending_invite_with_a_seat_at_their_level(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    other = _another_workspace(tool_context)
    # Sent by the Owner: organization Member, below the Admin, but Workspace
    # Admin of another workspace, which is not below the Admin there.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[(other, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    before = (pending.level, pending.workspace_access, pending.invited_by_id)

    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    assert result.data["results"] == [], result.content
    assert [e["email"] for e in result.data["errors"]] == [account.email]
    assert "Already invited" in result.data["errors"][0]["error"]
    pending.refresh_from_db()
    assert pending.status == InviteStatus.PENDING
    assert (pending.level, pending.workspace_access, pending.invited_by_id) == before
    send.assert_not_called()


@pytest.mark.parametrize(("actor_role", "allowed"), [("Admin", False), ("Owner", True)])
def test_only_an_owner_changes_a_pending_invite_with_no_workspace_seats(
    tool_context, mocker, actor_role, allowed
):
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, actor_role)
    account = _never_activated_invitee(tool_context)
    # Sent by the Owner on the Members page: Member, with no workspace seats.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[],
        invited_by=tool_context.user,
    )

    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    pending.refresh_from_db()
    assert (pending.status, pending.level) == (InviteStatus.PENDING, Level.MEMBER)
    if allowed:
        assert result.data["errors"] == [], result.content
        assert [r["status"] for r in result.data["results"]] == ["pending"]
        assert pending.workspace_access == [
            {
                "workspace_id": str(tool_context.workspace.id),
                "level": Level.WORKSPACE_MEMBER,
            }
        ]
        assert pending.invited_by_id == actor.user.id
        send.assert_called_once_with(
            account.email, tool_context.organization, actor.user
        )
    else:
        assert result.data["results"] == [], result.content
        assert "Already invited" in result.data["errors"][0]["error"]
        assert pending.workspace_access == []
        assert pending.invited_by_id == tool_context.user.id
        send.assert_not_called()


def test_an_admin_changes_their_own_pending_invite_with_no_workspace_seats(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    # Sent by this Admin on the Members page: Member, with no workspace
    # seats. The Owner-only rule is for invites someone else sent.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[],
        invited_by=actor.user,
    )

    result = run_tool("invite_users", {"emails": [account.email]}, actor)

    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    pending.refresh_from_db()
    assert (pending.status, pending.level) == (InviteStatus.PENDING, Level.MEMBER)
    assert pending.workspace_access == [
        {
            "workspace_id": str(tool_context.workspace.id),
            "level": Level.WORKSPACE_MEMBER,
        }
    ]
    assert pending.invited_by_id == actor.user.id
    send.assert_called_once_with(account.email, tool_context.organization, actor.user)
    assert not _has_active_access(account, tool_context.organization)


def test_an_admin_reruns_their_own_admin_invite_for_an_account_not_yet_activated(
    tool_context, mocker
):
    from accounts.models.organization_invite import InviteStatus
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    send = mocker.patch("accounts.utils.send_invite_email")
    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    # The Admin's own Members page invite, for Admin: the membership row
    # waiting for the accept is at Admin. With that invite pending and not
    # expired the row is waiting, not a removed member, so Reactivate's rule
    # does not refuse the Admin here.
    OrganizationMembership._base_manager.filter(
        user=account, organization=tool_context.organization
    ).update(role="Admin", level=Level.ADMIN)
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.ADMIN,
        seats=[(tool_context.workspace, Level.WORKSPACE_ADMIN)],
        invited_by=actor.user,
    )

    result = run_tool(
        "invite_users", {"emails": [account.email], "role": "Admin"}, actor
    )

    assert result.data["errors"] == [], result.content
    assert [r["status"] for r in result.data["results"]] == ["pending"]
    pending.refresh_from_db()
    assert (pending.status, pending.level) == (InviteStatus.PENDING, Level.ADMIN)
    assert pending.invited_by_id == actor.user.id
    send.assert_called_once_with(account.email, tool_context.organization, actor.user)
    assert not _has_active_access(account, tool_context.organization)


def test_a_merged_pending_invite_drops_workspaces_a_request_could_not_name(
    tool_context,
):
    from accounts.models.organization import Organization
    from accounts.models.organization_invite import InviteStatus
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level

    member = _member_in_the_organization(tool_context)
    kept = _another_workspace(tool_context)
    deleted = _another_workspace(tool_context)
    Workspace._base_manager.filter(pk=deleted.pk).update(deleted=True)
    turned_off = _another_workspace(tool_context)
    Workspace._base_manager.filter(pk=turned_off.pk).update(is_active=False)
    foreign_org = Organization.objects.create(
        name=f"Foreign Merge Org {uuid.uuid4().hex[:6]}"
    )
    foreign = Workspace.objects.create(
        name=f"Foreign Merge Workspace {uuid.uuid4().hex[:6]}",
        organization=foreign_org,
        is_default=True,
        is_active=True,
        created_by=tool_context.user,
    )
    pending = _pending_invite_for(
        tool_context,
        member,
        level=Level.MEMBER,
        seats=[
            (workspace, Level.WORKSPACE_MEMBER)
            for workspace in (kept, deleted, turned_off, foreign)
        ],
        invited_by=tool_context.user,
    )

    result = run_tool("invite_users", {"emails": [member.email]}, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    pending.refresh_from_db()
    assert pending.status == InviteStatus.ACCEPTED
    # Only the live workspace of this organization is merged in, beside the
    # requested one; no seat is written in the others.
    assert {entry["workspace_id"] for entry in pending.workspace_access} == {
        str(tool_context.workspace.id),
        str(kept.id),
    }
    assert set(
        WorkspaceMembership._base_manager.filter(user=member).values_list(
            "workspace_id", flat=True
        )
    ) == {tool_context.workspace.id, kept.id}
    [reported] = result.data["results"]
    assert reported["organization_role"] == "Member"
    assert sorted(reported["workspaces"]) == sorted(
        [tool_context.workspace.name, kept.name]
    )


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
        user=tool_context.user,
        organization=other_org,
        workspace=other_workspace,
        support_session=False,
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
    from accounts.models.user import OrgApiKey

    key = _someone_elses_key(tool_context)
    publish = mocker.patch("accounts.key_cache.publish_key_revocation")

    with django_capture_on_commit_callbacks(execute=True):
        result = run_tool("revoke_api_key", {"key_id": str(key.id)}, tool_context)
        publish.assert_not_called()

    assert not result.is_error, result.content
    publish.assert_called_once_with(key.api_key, key.secret_key)
    key.refresh_from_db()
    assert key.enabled is False
    assert key.deleted is True
    assert key.deleted_at is not None
    assert not OrgApiKey.no_workspace_objects.filter(pk=key.pk).exists()


def test_revoked_key_is_soft_deleted_and_cannot_be_reenabled(tool_context):
    from rest_framework.test import APIClient

    from accounts.models.user import OrgApiKey

    key = _someone_elses_key(tool_context)
    result = run_tool("revoke_api_key", {"key_id": str(key.id)}, tool_context)

    assert not result.is_error, result.content
    assert "cannot be re-enabled" in result.content
    assert "Disabled" not in result.content
    stored = OrgApiKey.all_objects.get(pk=key.pk)
    assert stored.enabled is False
    assert stored.deleted is True
    assert stored.deleted_at is not None

    client = APIClient()
    client.force_authenticate(user=tool_context.user)
    resp = client.post(
        "/accounts/key/enable_key/",
        {"key_id": str(key.id)},
        format="json",
    )
    assert resp.status_code == 400
    stored.refresh_from_db()
    assert stored.enabled is False
    assert stored.deleted is True


def test_the_revoke_tool_description_says_a_revoke_is_permanent():
    from ai_tools.registry import registry

    description = registry.get("revoke_api_key").description

    assert "Permanently" in description
    assert "cannot be re-enabled" in description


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


def test_a_role_change_does_not_reveal_an_invitee_homed_elsewhere(tool_context):
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from tfc.constants.levels import Level

    account = User.objects.create_user(
        email=f"invitee-{uuid.uuid4().hex[:8]}@example.com",
        name="Invitee",
        organization=Organization.objects.create(name="Other Org"),
        is_active=False,
    )
    _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[],
        invited_by=tool_context.user,
    )
    params = {"new_role": "Viewer", "level": "org"}
    foreign, missing = [
        run_tool("update_user_role", {**params, "user_id": str(user_id)}, tool_context)
        for user_id in (account.id, uuid.uuid4())
    ]

    assert foreign.is_error and missing.is_error
    assert foreign.error_code == missing.error_code == "NOT_FOUND"
    assert foreign.content == missing.content


@pytest.mark.parametrize("name", ["", " \t\n"])
def test_blank_workspace_name_is_not_written(tool_context, name):
    from accounts.models.workspace import Workspace

    workspace = tool_context.workspace
    count = Workspace.no_workspace_objects.filter(
        organization=tool_context.organization
    ).count()
    created = run_tool("create_workspace", {"name": name}, tool_context)
    assert created.error_code == "VALIDATION_ERROR"
    assert (
        Workspace.no_workspace_objects.filter(
            organization=tool_context.organization
        ).count()
        == count
    )

    original = (workspace.name, workspace.display_name, workspace.description)
    updated = run_tool(
        "update_workspace",
        {"workspace_id": str(workspace.pk), "name": name, "description": "changed"},
        tool_context,
    )
    assert updated.error_code == "VALIDATION_ERROR"
    workspace.refresh_from_db()
    assert (workspace.name, workspace.display_name, workspace.description) == original


def test_create_workspace_trims_the_name_and_refuses_it_a_second_time(tool_context):
    from accounts.models.workspace import Workspace

    created = run_tool("create_workspace", {"name": " Beta "}, tool_context)

    assert not created.is_error, created.content
    assert created.data["name"] == "Beta"
    workspace = Workspace.objects.get(pk=created.data["workspace_id"])
    assert (workspace.name, workspace.display_name) == ("Beta", "Beta")
    again = run_tool("create_workspace", {"name": "Beta"}, tool_context)
    assert again.error_code == "VALIDATION_ERROR", again.content
    assert "'Beta' already exists" in again.content


def test_create_workspace_says_how_long_a_name_can_be(tool_context):
    too_long = run_tool("create_workspace", {"name": "x" * 256}, tool_context)
    assert too_long.error_code == "VALIDATION_ERROR", too_long.content
    assert "at most 255 characters" in too_long.content

    longest = run_tool("create_workspace", {"name": "x" * 255}, tool_context)
    assert not longest.is_error, longest.content


def test_a_demotion_through_the_assistant_takes_away_admin_access(tool_context):
    from accounts.models.organization_membership import OrganizationMembership
    from ai_tools.base import ToolContext
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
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
        support_session=False,
    )
    refused = run_tool("create_workspace", {"name": "Blocked Workspace"}, as_target)
    assert refused.error_code == "PERMISSION_DENIED", refused.content


def test_an_admin_cannot_demote_a_peer_admin_through_the_assistant(tool_context):
    from accounts.models.organization_membership import OrganizationMembership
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

    assert result.is_error, result.content
    assert result.error_code == "PERMISSION_DENIED", result.content
    membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert (membership.level, membership.role) == (Level.ADMIN, "Admin")


def test_member_role_service_refuses_peer_admin_demotion_and_allows_owner(tool_context):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.services.member_role_service import (
        MemberRoleUpdateError,
        update_member_role,
    )
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    owner_ctx = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    admin_ctx = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )

    with pytest.raises(MemberRoleUpdateError) as exc_info:
        update_member_role(
            organization=tool_context.organization,
            actor=admin_ctx.user,
            target_user_id=target.id,
            org_level=Level.MEMBER,
        )
    assert exc_info.value.code == "ROLE_ASSIGN_FORBIDDEN"
    assert exc_info.value.status_code == 403
    membership = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert (membership.level, membership.role) == (Level.ADMIN, "Admin")

    update_member_role(
        organization=tool_context.organization,
        actor=owner_ctx.user,
        target_user_id=target.id,
        org_level=Level.MEMBER,
    )
    membership.refresh_from_db()
    assert (membership.level, membership.role) == (Level.MEMBER, "Member")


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


def _add_to_workspace(actor, workspace, target, role="workspace_member"):
    return run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(workspace.id),
            "user_id": str(target.id),
            "role": role,
        },
        actor,
    )


def test_a_workspace_grant_through_the_assistant_moves_its_level(tool_context):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = _add_to_workspace(
        actor, tool_context.workspace, target, role="workspace_viewer"
    )

    assert not result.is_error, result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)


def test_the_assistant_finds_a_member_by_their_membership_here(tool_context):
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    # The account points at the organization it signed up in; it belongs to
    # this one through its membership row.
    home = Organization.objects.create(name=f"Home Org {uuid.uuid4().hex[:8]}")
    target = User.objects.create_user(
        email=f"tool-joined-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Joined Member",
        organization=home,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=target,
        organization=tool_context.organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )

    result = _add_to_workspace(actor, tool_context.workspace, target)

    assert not result.is_error, result.content
    assert result.data["action"] == "added"
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert (seat.level, seat.is_active) == (Level.WORKSPACE_MEMBER, True)
    assert seat.organization_membership_id == membership.id


def _pending_member_invite(tool_context, target):
    from accounts.models.organization_invite import OrganizationInvite
    from tfc.constants.levels import Level

    return OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=target.email,
        level=Level.MEMBER,
        invited_by=tool_context.user,
    )


@pytest.mark.parametrize("pending_invite", [False, True])
def test_the_assistant_leaves_a_member_whose_membership_here_ended(
    tool_context, pending_invite
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)
    OrganizationMembership.no_workspace_objects.filter(
        user=target, organization=tool_context.organization
    ).update(is_active=False)
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    seat.is_active = False
    seat.save(update_fields=["is_active"])
    if pending_invite:
        _pending_member_invite(tool_context, target)

    result = _add_to_workspace(
        actor, tool_context.workspace, target, role="workspace_admin"
    )

    assert result.error_code == "NOT_FOUND", result.content
    seat.refresh_from_db()
    assert not seat.is_active
    assert (seat.role, seat.level) == ("workspace_member", Level.WORKSPACE_MEMBER)


def test_add_workspace_member_reads_the_membership_again_under_the_account_lock(
    tool_context, mocker
):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from accounts.services import member_role_service

    org = tool_context.organization
    target = _member_in_the_organization(tool_context)
    _pending_member_invite(tool_context, target)
    workspace = Workspace.objects.create(
        organization=org,
        name="Second workspace",
        is_active=True,
        created_by=tool_context.user,
    )
    lock = member_role_service._lock_accounts

    def remove_then_lock(organization, *user_ids):
        # Change the stored row between the initial read and the real lock.
        rows = OrganizationMembership.no_workspace_objects.filter(
            organization=organization, user_id=target.id, is_active=True
        )
        assert rows.update(is_active=False) == 1
        return lock(organization, *user_ids)

    account_lock = mocker.patch.object(
        member_role_service, "_lock_accounts", side_effect=remove_then_lock
    )

    result = _add_to_workspace(tool_context, workspace, target)

    account_lock.assert_called_once()
    assert account_lock.call_args.args[0] == org
    assert target.id in account_lock.call_args.args[1:]
    assert result.error_code == "VALIDATION_ERROR", result.content
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=workspace
    ).exists()


def test_the_assistant_refuses_an_unknown_workspace_role(tool_context):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = _add_to_workspace(actor, tool_context.workspace, target, role="SuperAdmin")

    assert result.error_code == "VALIDATION_ERROR", result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level) == ("workspace_member", Level.WORKSPACE_MEMBER)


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


def _add_member(actor, tool_context, target, role):
    return run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(tool_context.workspace.id),
            "user_id": str(target.id),
            "role": role,
        },
        actor,
    )


# The workspace role a seat stores when an organization role or an older display
# label is requested. Workspace roles are stored as given.
STORED_ROLE = {
    "Owner": "workspace_admin",
    "Admin": "workspace_admin",
    "Member": "workspace_member",
    "Operator": "workspace_operator",
    "Viewer": "workspace_viewer",
    "Workspace Admin": "workspace_admin",
    "Workspace Member": "workspace_member",
    "Workspace Operator": "workspace_operator",
    "Workspace Viewer": "workspace_viewer",
}


def _seat(tool_context, target):
    from accounts.models.workspace import WorkspaceMembership

    return WorkspaceMembership._base_manager.get(
        user=target, workspace=tool_context.workspace
    )


def _member_without_a_seat(tool_context):
    """An organization Member with no row at all in the chat's workspace."""
    from accounts.models.workspace import WorkspaceMembership

    target = _member_in_the_organization(tool_context)
    WorkspaceMembership._base_manager.filter(
        user=target, workspace=tool_context.workspace
    ).delete()
    return target


def _member_with_an_admin_seat(tool_context, *, removed=False):
    """An organization Member whose seat in the chat's workspace is at Workspace
    Admin, soft-deleted when ``removed``."""
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    target = _member_in_the_organization(tool_context)
    seats = WorkspaceMembership._base_manager.filter(
        user=target, workspace=tool_context.workspace
    )
    seats.update(
        role="workspace_admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=not removed,
        deleted=removed,
    )
    return target


@pytest.mark.parametrize("role", ["superuser", "Workspace Owner", ""])
def test_adding_a_member_with_an_unknown_role_changes_nothing(tool_context, role):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = _add_member(actor, tool_context, target, role)

    assert result.error_code == "VALIDATION_ERROR", result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert seat.role == OrganizationRoles.WORKSPACE_MEMBER


@pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
def test_adding_a_member_accepts_each_known_role(tool_context, role):
    """An organization role is stored as its workspace role, with a level."""
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    target = _member_in_the_organization(tool_context)

    result = _add_member(actor, tool_context, target, role)

    assert not result.is_error, result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    expected = STORED_ROLE.get(role, role)
    assert (seat.role, seat.level) == (expected, Level.STRING_TO_LEVEL[expected])
    assert seat.level <= Level.WORKSPACE_ADMIN
    assert result.data["role"] == expected


def test_an_admin_cannot_add_a_member_as_owner(tool_context):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = _add_member(actor, tool_context, target, "Owner")

    assert result.error_code == "PERMISSION_DENIED", result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level) == ("workspace_member", Level.WORKSPACE_MEMBER)


def test_an_admin_adding_a_member_as_admin_stores_the_workspace_role(tool_context):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)

    result = _add_member(actor, tool_context, target, "Admin")

    assert not result.is_error, result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=target, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level) == ("workspace_admin", Level.WORKSPACE_ADMIN)


@pytest.mark.parametrize("role", ["Viewer", "Workspace Member", "workspace_admin"])
def test_adding_a_member_with_no_seat_creates_it_with_its_level(tool_context, role):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    target = _member_without_a_seat(tool_context)

    result = _add_member(actor, tool_context, target, role)

    assert not result.is_error, result.content
    assert result.data["action"] == "added"
    seat = _seat(tool_context, target)
    expected = STORED_ROLE.get(role, role)
    assert (seat.role, seat.level) == (expected, Level.STRING_TO_LEVEL[expected])
    assert (seat.is_active, seat.deleted) == (True, False)


@pytest.mark.parametrize("role", ["Viewer", "Workspace Member", "workspace_viewer"])
def test_adding_back_a_removed_member_sets_the_new_role_and_level(tool_context, role):
    """A removed seat comes back at the role asked for, not at its old level."""
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    target = _member_with_an_admin_seat(tool_context, removed=True)

    result = _add_member(actor, tool_context, target, role)

    assert not result.is_error, result.content
    assert result.data["action"] == "re-added"
    seat = _seat(tool_context, target)
    expected = STORED_ROLE.get(role, role)
    assert (seat.role, seat.level) == (expected, Level.STRING_TO_LEVEL[expected])
    assert (seat.is_active, seat.deleted) == (True, False)


def test_an_admin_cannot_readd_a_removed_member_as_owner(tool_context):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_with_an_admin_seat(tool_context, removed=True)

    result = _add_member(actor, tool_context, target, "Owner")

    assert result.is_error
    assert result.error_code == "PERMISSION_DENIED", result.content
    rows = WorkspaceMembership._base_manager.filter(
        user=target, workspace=tool_context.workspace
    )
    assert rows.count() == 1
    seat = _seat(tool_context, target)
    assert (seat.is_active, seat.deleted) == (False, True)
    assert (seat.role, seat.level) == ("workspace_admin", Level.WORKSPACE_ADMIN)


@pytest.mark.parametrize("role", ["superuser", "Workspace Owner", ""])
def test_an_invite_with_an_unknown_role_creates_nothing(tool_context, role):
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": role}, actor)

    assert result.error_code == "VALIDATION_ERROR", result.content
    assert not User.objects.filter(email=email).exists()
    # Nor the pending invite, which is written before the account.
    assert not OrganizationInvite.objects.filter(target_email__iexact=email).exists()


@pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
def test_an_invite_accepts_each_known_role(tool_context, role):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": role}, actor)

    assert not result.is_error, result.content
    expected = STORED_ROLE.get(role, role)
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email=email
    )
    assert invite.status == InviteStatus.PENDING
    assert invite.workspace_access == [
        {
            "workspace_id": str(tool_context.workspace.id),
            "level": Level.STRING_TO_LEVEL[expected],
        }
    ]
    invited_user = User.objects.get(email=email)
    invite.accept(invited_user)
    seat = WorkspaceMembership.no_workspace_objects.get(
        user=invited_user, workspace=tool_context.workspace
    )
    assert (seat.role, seat.level) == (expected, Level.STRING_TO_LEVEL[expected])


@pytest.mark.parametrize(
    ("removed", "expected_role"),
    [
        # A current seat above the requested role is kept, as an invite
        # never lowers a seat.
        (False, "workspace_admin"),
        # A removed seat comes back at the requested role.
        (True, "workspace_viewer"),
    ],
)
def test_an_invite_as_viewer_keeps_a_seats_role_and_level_together(
    tool_context, removed, expected_role
):
    """The seat's level moves with its role, for a current or a removed seat,
    so access checks read the level of the role shown."""
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles
    from tfc.permissions.utils import get_effective_workspace_level

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    target = _member_with_an_admin_seat(tool_context, removed=removed)

    result = run_tool(
        "invite_users", {"emails": [target.email], "role": "workspace_viewer"}, actor
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == []
    seat = _seat(tool_context, target)
    assert (seat.role, seat.level) == (
        expected_role,
        Level.STRING_TO_LEVEL[expected_role],
    )
    assert (seat.is_active, seat.deleted) == (True, False)
    effective = get_effective_workspace_level(
        target, tool_context.workspace.id, organization=tool_context.organization
    )
    # Workspace Admin access only while the seat shows workspace_admin.
    assert (effective >= Level.WORKSPACE_ADMIN) == (expected_role == "workspace_admin")


def test_an_invite_keeps_an_older_owner_seat_at_the_workspace_admin_level(
    tool_context,
):
    """An older seat with an Owner role and no level reads as the Owner level.
    The seat the invite keeps is held at Workspace Admin, the level of the
    workspace role it shows, never at an organization level."""
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    target = _member_in_the_organization(tool_context)
    WorkspaceMembership._base_manager.filter(
        user=target, workspace=tool_context.workspace
    ).update(role="Owner", level=None)

    result = run_tool(
        "invite_users", {"emails": [target.email], "role": "workspace_viewer"}, actor
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == []
    seat = _seat(tool_context, target)
    assert (seat.role, seat.level) == ("workspace_admin", Level.WORKSPACE_ADMIN)
    assert (seat.is_active, seat.deleted) == (True, False)


@pytest.mark.parametrize("new_role", ["Viewer", "Admin"])
def test_a_role_change_leaves_a_pending_invite_above_the_actor_as_it_was(
    tool_context, new_role
):
    from accounts.models.organization_invite import InviteStatus
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, "Admin")
    # Not activated yet: its membership row waits, at Member, on the invite.
    account = _never_activated_invitee(tool_context)
    other = _another_workspace(tool_context)
    # Sent by the Owner, for Admin: not below the Admin.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.ADMIN,
        seats=[(other, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    before = (pending.level, pending.workspace_access, pending.invited_by_id)

    result = run_tool(
        "update_user_role",
        {"user_id": str(account.id), "new_role": new_role, "level": "org"},
        actor,
    )

    assert result.error_code == "PERMISSION_DENIED", result.content
    assert "pending invite" in result.content
    pending.refresh_from_db()
    assert pending.status == InviteStatus.PENDING
    assert (pending.level, pending.workspace_access, pending.invited_by_id) == before
    # Nothing else the role change writes is kept either.
    membership = _org_membership_of(account, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, False)
    account.refresh_from_db()
    assert account.organization_role == "Member"
    assert not WorkspaceMembership._base_manager.filter(user=account).exists()


@pytest.mark.parametrize("new_role", ["Viewer", "Admin"])
def test_a_role_change_records_the_actor_on_a_pending_invite_it_rewrites(
    tool_context, new_role
):
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    # Sent by the Owner: Member, with a workspace member seat, all below the
    # Admin, so the Admin may change it.
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )

    result = run_tool(
        "update_user_role",
        {"user_id": str(account.id), "new_role": new_role, "level": "org"},
        actor,
    )

    assert not result.is_error, result.content
    pending.refresh_from_db()
    # The role change carried over to the invite, which now names the Admin
    # as its inviter, so its accept writes the memberships as theirs.
    assert (pending.status, pending.level, pending.invited_by_id) == (
        InviteStatus.PENDING,
        Level.STRING_TO_LEVEL[new_role],
        actor.user.id,
    )


def test_a_role_change_records_the_actor_only_on_the_invites_it_weighed(
    tool_context, mocker
):
    from django.db.models.query import QuerySet

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from ai_tools.tools.users import update_user_role as role_tool
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    owner = tool_context.user
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=owner,
    )
    armed = []
    late = []
    apply = role_tool._apply
    exists = QuerySet.exists

    def apply_then_arm(*args, **kwargs):
        refused = apply(*args, **kwargs)
        armed.append(True)
        return refused

    def exists_then_insert(queryset):
        found = exists(queryset)
        # The first invite check after the role change: another pending
        # invite for the address, in another case, commits right after it.
        if armed and not late and queryset.model is OrganizationInvite:
            late.append(None)  # Set first: the insert never fires this again.
            late[0] = OrganizationInvite.objects.create(
                organization=tool_context.organization,
                target_email=account.email.upper(),
                level=Level.VIEWER,
                workspace_access=[],
                invited_by=owner,
            )
        return found

    mocker.patch.object(role_tool, "_apply", side_effect=apply_then_arm)
    mocker.patch.object(QuerySet, "exists", exists_then_insert)

    result = run_tool(
        "update_user_role",
        {"user_id": str(account.id), "new_role": "Viewer", "level": "org"},
        actor,
    )

    assert not result.is_error, result.content
    assert late, "the late invite was never written"
    pending.refresh_from_db()
    assert pending.invited_by_id == actor.user.id
    # Written after the check, never weighed: its inviter is left as it was.
    late[0].refresh_from_db()
    assert (late[0].status, late[0].invited_by_id) == (InviteStatus.PENDING, owner.id)


def test_a_role_change_keeps_nothing_of_an_invite_written_before_its_rewrite(
    tool_context, mocker
):
    from django.db.models.query import QuerySet

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from ai_tools.tools.users import update_user_role as role_tool
    from tfc.constants.levels import Level

    actor = _actor_at(tool_context, "Admin")
    account = _never_activated_invitee(tool_context)
    owner = tool_context.user
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=owner,
    )
    # Pending, but for another address until the run moves it to this one,
    # so the weigh does not see it.
    late = OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=f"elsewhere-{uuid.uuid4().hex[:8]}@example.com",
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=owner,
    )

    def snapshot(invite):
        invite.refresh_from_db()
        return (
            invite.target_email,
            invite.status,
            invite.level,
            invite.workspace_access,
            invite.invited_by_id,
        )

    late_before = snapshot(late)
    pending_before = snapshot(pending)
    apply = role_tool._apply
    update = QuerySet.update
    written = []
    stamped = []

    def write_then_apply(*args, **kwargs):
        # After the weigh, before the service rewrites the pending invites:
        # another pending invite for the address, in another case, appears.
        OrganizationInvite.objects.filter(pk=late.pk).update(
            target_email=account.email.upper()
        )
        written.append(True)
        return apply(*args, **kwargs)

    def update_and_record(queryset, **kwargs):
        if queryset.model is OrganizationInvite and "invited_by" in kwargs:
            stamped.extend(queryset.values_list("pk", flat=True))
        return update(queryset, **kwargs)

    mocker.patch.object(role_tool, "_apply", side_effect=write_then_apply)
    mocker.patch.object(QuerySet, "update", update_and_record)

    result = run_tool(
        "update_user_role",
        {"user_id": str(account.id), "new_role": "Viewer", "level": "org"},
        actor,
    )

    assert written, "the late invite was never written"
    assert result.error_code == "PERMISSION_DENIED", result.content
    assert "pending invite" in result.content
    # Never weighed: the call is refused before any stamp, and the
    # service's rewrite of it is not kept. (The stamp's id scope itself is
    # covered by the weighed-invites test above.)
    assert stamped == []
    assert snapshot(late) == late_before
    assert late_before[1] == InviteStatus.PENDING
    # Nothing else the refused change wrote is kept either.
    assert snapshot(pending) == pending_before
    membership = _org_membership_of(account, tool_context.organization)
    assert (membership.level, membership.is_active) == (Level.MEMBER, False)
    account.refresh_from_db()
    assert account.organization_role == "Member"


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


@pytest.mark.parametrize("stays_elsewhere", [True, False])
@pytest.mark.parametrize("tool_name", ["deactivate_user", "remove_user"])
def test_a_removed_member_revokes_created_gateway_keys_in_scope(
    tool_context,
    tool_name,
    stays_elsewhere,
    mocker,
    django_capture_on_commit_callbacks,
):
    """Removing or deactivating a member revokes the gateway keys they created
    in the target organization (or globally when no active seat remains), while
    leaving teammates' keys and other organizations' keys untouched."""
    from agentcc.models import AgentccAPIKey, AgentccEEAgentKey

    org = tool_context.organization
    target = _member_in_the_organization(tool_context)
    _, second_workspace = _second_organization_with_membership(
        target, membership_active=stays_elsewhere
    )

    def gateway_key(organization, creator, name):
        return AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            user=creator,
            name=name,
            gateway_key_id=f"gw-{name}",
            status=AgentccAPIKey.ACTIVE,
        )

    def agent_key(workspace, name):
        key = gateway_key(workspace.organization, target, name)
        AgentccEEAgentKey.objects.create(
            organization=workspace.organization, workspace=workspace, api_key=key
        )
        return key

    shared_here = gateway_key(org, target, "shared")
    shared_elsewhere = gateway_key(
        second_workspace.organization, target, "shared-elsewhere"
    )
    teammate_key = gateway_key(org, tool_context.user, "teammate")
    own_agent = agent_key(tool_context.workspace, "agent")
    agent_elsewhere = agent_key(second_workspace, "agent-elsewhere")
    revoke_on_gateway = mocker.patch(
        "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
        return_value=True,
    )
    revoke_grants = mocker.patch("mcp_server.oauth_revocation.revoke_mcp_oauth_grants")

    with django_capture_on_commit_callbacks(execute=True):
        result = run_tool(tool_name, {"user_id": str(target.id)}, tool_context)
        revoke_on_gateway.assert_not_called()

    assert not result.is_error, result.content
    for key in (
        shared_here,
        shared_elsewhere,
        teammate_key,
        own_agent,
        agent_elsewhere,
    ):
        key.refresh_from_db()
    assert teammate_key.status == AgentccAPIKey.ACTIVE
    assert shared_here.status == AgentccAPIKey.REVOKED
    assert own_agent.status == AgentccAPIKey.REVOKED
    # Keys in another organization go only when the whole account is turned off.
    expected_elsewhere = (
        AgentccAPIKey.ACTIVE if stays_elsewhere else AgentccAPIKey.REVOKED
    )
    assert shared_elsewhere.status == expected_elsewhere
    assert agent_elsewhere.status == expected_elsewhere
    revoked = {call.args[0] for call in revoke_on_gateway.call_args_list}
    assert revoked == (
        {"gw-shared", "gw-agent"}
        if stays_elsewhere
        else {"gw-shared", "gw-shared-elsewhere", "gw-agent", "gw-agent-elsewhere"}
    )
    revoke_grants.assert_any_call(user_id=target.id, organization_id=org.id)


# ===================================================================
# WRITE TOOLS: members are found through their organization membership
# ===================================================================


def _homed_elsewhere(tool_context, *, seat_here=True, active=True):
    """An Owner of another organization, with a Member seat in the chat's
    organization when ``seat_here`` (inactive unless ``active``)."""
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    home = Organization.objects.create(name=f"Home Org {uuid.uuid4().hex[:6]}")
    account = User.objects.create_user(
        email=f"away-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Away",
        organization=home,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=account,
        organization=home,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    if seat_here:
        OrganizationMembership.no_workspace_objects.update_or_create(
            user=account,
            organization=tool_context.organization,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": active,
            },
        )
    return account


def _removed_but_still_linked(tool_context):
    """A member with no seat in the chat's workspace, whose organization
    membership is inactive while the legacy organization link still names the
    chat's organization."""
    from accounts.models.organization_membership import OrganizationMembership

    target = _member_without_a_seat(tool_context)
    OrganizationMembership.no_workspace_objects.filter(
        user=target, organization=tool_context.organization
    ).update(is_active=False)
    target.refresh_from_db()
    assert target.organization_id == tool_context.organization.id
    return target


def _role_change_params(target):
    return {"user_id": str(target.id), "new_role": "Viewer", "level": "org"}


def _workspace_grant_params(tool_context, target):
    return {
        "workspace_id": str(tool_context.workspace.id),
        "user_id": str(target.id),
        "role": "workspace_member",
    }


def _tool_params(tool_name, tool_context, target):
    if tool_name == "update_user_role":
        return _role_change_params(target)
    if tool_name == "add_workspace_member":
        return _workspace_grant_params(tool_context, target)
    return {"user_id": str(target.id)}


MEMBERSHIP_LOOKUP_TOOLS = [
    "add_workspace_member",
    "deactivate_user",
    "remove_user",
    "update_user_role",
]


@pytest.mark.parametrize("tool_name", MEMBERSHIP_LOOKUP_TOOLS)
def test_a_removed_member_is_not_found_by_the_user_tools(tool_context, tool_name):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    target = _removed_but_still_linked(tool_context)

    result = run_tool(
        tool_name, _tool_params(tool_name, tool_context, target), tool_context
    )

    assert result.is_error, result.content
    assert result.error_code == "NOT_FOUND"
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=tool_context.workspace
    ).exists()
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=target, organization=tool_context.organization, is_active=True
    ).exists()
    target.refresh_from_db()
    assert target.is_active is True


@pytest.mark.parametrize("tool_name", MEMBERSHIP_LOOKUP_TOOLS)
def test_an_account_with_no_seat_here_is_not_found_by_the_user_tools(
    tool_context, tool_name
):
    from accounts.models.workspace import WorkspaceMembership

    target = _homed_elsewhere(tool_context, seat_here=False)

    result = run_tool(
        tool_name, _tool_params(tool_name, tool_context, target), tool_context
    )

    assert result.is_error, result.content
    assert result.error_code == "NOT_FOUND"
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=tool_context.workspace
    ).exists()
    target.refresh_from_db()
    assert target.is_active is True


def test_an_account_with_an_inactive_seat_here_is_not_found(tool_context):
    target = _homed_elsewhere(tool_context, active=False)

    result = run_tool("update_user_role", _role_change_params(target), tool_context)

    assert result.is_error, result.content
    assert result.error_code == "NOT_FOUND"


def test_a_role_change_answers_another_organizations_account_as_a_missing_one(
    tool_context,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.user import User

    elsewhere = _homed_elsewhere(tool_context, seat_here=False)
    missing = {"user_id": str(uuid.uuid4()), "new_role": "Viewer", "level": "org"}
    # A first call, not measured, so neither measured call pays for loading
    # the chat's context.
    run_tool(
        "update_user_role",
        {"user_id": str(uuid.uuid4()), "new_role": "Viewer", "level": "org"},
        tool_context,
    )

    with CaptureQueriesContext(connection) as elsewhere_queries:
        elsewhere_result = run_tool(
            "update_user_role", _role_change_params(elsewhere), tool_context
        )
    with CaptureQueriesContext(connection) as missing_queries:
        missing_result = run_tool("update_user_role", missing, tool_context)

    assert elsewhere_result.error_code == "NOT_FOUND", elsewhere_result.content
    assert (elsewhere_result.error_code, elsewhere_result.content) == (
        missing_result.error_code,
        missing_result.content,
    )
    # One account read each, the scoped locking one: the account of another
    # organization is not read again, so it answers as a missing id does.
    account_table = f'"{User._meta.db_table}"'

    def account_reads(queries):
        return [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith("SELECT") and f"FROM {account_table}" in q["sql"]
        ]

    assert len(account_reads(elsewhere_queries)) == 1, account_reads(elsewhere_queries)
    assert len(account_reads(missing_queries)) == 1, account_reads(missing_queries)
    assert len(elsewhere_queries.captured_queries) == len(
        missing_queries.captured_queries
    )


def test_a_role_change_for_a_member_homed_elsewhere_leaves_their_home_role(
    tool_context,
):
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    target = _homed_elsewhere(tool_context)
    home_id = target.organization_id

    result = run_tool("update_user_role", _role_change_params(target), tool_context)

    assert not result.is_error, result.content
    here = OrganizationMembership.no_workspace_objects.get(
        user=target, organization=tool_context.organization
    )
    assert here.level == Level.from_string("Viewer")
    home = OrganizationMembership.no_workspace_objects.get(
        user=target, organization_id=home_id
    )
    assert home.level == Level.OWNER
    assert home.is_active is True
    target.refresh_from_db()
    assert target.organization_id == home_id
    assert target.organization_role == "Owner"


def test_a_role_change_reaches_an_account_homed_elsewhere_that_waits_on_an_invite(
    tool_context,
):
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level

    # Inactive here, waiting on a pending invite here, as on the Members page.
    target = _homed_elsewhere(tool_context, active=False)
    home_id = target.organization_id
    invite = _pending_invite_for(
        tool_context, target, level=Level.MEMBER, seats=[], invited_by=tool_context.user
    )

    result = run_tool("update_user_role", _role_change_params(target), tool_context)

    assert not result.is_error, result.content
    invite.refresh_from_db()
    assert invite.level == Level.from_string("Viewer")
    home = OrganizationMembership.no_workspace_objects.get(
        user=target, organization_id=home_id
    )
    assert (home.level, home.is_active) == (Level.OWNER, True)
    target.refresh_from_db()
    assert target.organization_id == home_id
    assert target.organization_role == "Owner"


def test_a_workspace_grant_for_a_member_homed_elsewhere_adds_the_seat(tool_context):
    target = _homed_elsewhere(tool_context)

    result = _add_member(tool_context, tool_context, target, "workspace_member")

    assert not result.is_error, result.content
    seat = _seat(tool_context, target)
    assert seat.is_active is True
    assert seat.role == "workspace_member"


@pytest.mark.parametrize("tool_name", ["deactivate_user", "remove_user"])
def test_a_member_homed_elsewhere_is_removed_from_this_organization_only(
    tool_context, tool_name
):
    from accounts.models.organization_membership import OrganizationMembership

    target = _homed_elsewhere(tool_context)
    home_id = target.organization_id

    result = run_tool(tool_name, {"user_id": str(target.id)}, tool_context)

    assert not result.is_error, result.content
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=target, organization=tool_context.organization, is_active=True
    ).exists()
    assert OrganizationMembership.no_workspace_objects.filter(
        user=target, organization_id=home_id, is_active=True
    ).exists()
    target.refresh_from_db()
    assert target.is_active is True


def test_an_invite_recognizes_a_member_homed_elsewhere(tool_context):
    from accounts.models.organization_invite import (
        InviteStatus,
        OrganizationInvite,
    )
    from accounts.models.user import User

    target = _homed_elsewhere(tool_context)
    email = target.email.lower()

    result = run_tool("invite_users", {"emails": [email]}, tool_context)

    assert result.data["errors"] == [], result.content
    assert len(result.data["results"]) == 1, result.content
    assert User.objects.get(email__iexact=email).pk == target.pk
    assert not OrganizationInvite.objects.filter(
        target_email__iexact=email, status=InviteStatus.PENDING
    ).exists()


def test_an_invite_leaves_an_account_with_only_an_inactive_seat_here_pending(
    tool_context,
):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    target = _homed_elsewhere(tool_context, active=False)
    email = target.email.lower()

    result = run_tool("invite_users", {"emails": [email]}, tool_context)

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [(r["email"], r["status"]) for r in result.data["results"]] == [
        (email, "pending")
    ]
    invite = OrganizationInvite.objects.get(
        organization=tool_context.organization, target_email__iexact=email
    )
    # The account has a row here, so the invite names it, as its accept needs.
    assert (invite.status, invite.accepted_by_id) == (InviteStatus.PENDING, target.id)
    membership = _org_membership_of(target, tool_context.organization)
    assert membership is not None and membership.is_active is False


def test_create_workspace_tool_refuses_past_the_workspace_plan_limit(
    tool_context, monkeypatch
):
    import sys

    from accounts.models.workspace import Workspace
    from ee.usage import deployment
    from ee.usage.services import entitlements

    monkeypatch.setattr(
        deployment.DeploymentMode, "is_cloud", staticmethod(lambda: True)
    )
    monkeypatch.setattr(
        entitlements.Entitlements,
        "get_entitlement",
        staticmethod(lambda org_id, feature, use_cache=True: 1),
    )
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", None)
    org = tool_context.organization
    before = Workspace.objects.filter(organization=org).count()

    result = run_tool("create_workspace", {"name": "over-the-limit"}, tool_context)

    assert result.is_error, result.content
    assert result.error_code == "ENTITLEMENT_LIMIT", result.content
    assert "Upgrade your plan" in result.content
    assert result.data["limit"] == 1
    assert Workspace.objects.filter(organization=org).count() == before
    assert not Workspace.objects.filter(
        organization=org, name="over-the-limit"
    ).exists()
