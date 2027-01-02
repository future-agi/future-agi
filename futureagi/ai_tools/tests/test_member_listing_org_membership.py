"""The user tools list, count and look up only current members of the
organization, by the rule of ``User.get_membership_level``: an active,
non-deleted membership of the organization, or the legacy
``User.organization`` link for an account with no membership rows for it.
A removed member, whose membership is inactive or deleted, is left out even
while ``User.organization`` still names the organization."""

import uuid

import pytest

from ai_tools.tests.conftest import run_tool

REMOVED_STATES = [
    "org_membership_inactive",
    "org_membership_deleted",
]
LEGACY_STATE = "no_org_membership"
SEAT_STATES = [*REMOVED_STATES, LEGACY_STATE]


def _active_member(tool_context):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    return _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="listed-member",
    )


def _seat_without_org_membership(tool_context, state):
    """A user of the organization with an active workspace row in the context
    workspace, whose organization membership is in ``state``: removed
    (inactive or deleted row) or a legacy account with no rows at all."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    workspace = tool_context.workspace

    if state == LEGACY_STATE:
        user = User.objects.create_user(
            email=f"legacy-seat-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="legacy-seat",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
        )
        # A legacy account: the FK to the organization and no membership rows.
        OrganizationMembership._base_manager.filter(user=user).delete()
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "organization_membership": None,
                "is_active": True,
            },
        )
        assert not OrganizationMembership._base_manager.filter(user=user).exists()
    else:
        user = _active_member(tool_context)
        rows = OrganizationMembership._base_manager.filter(user=user, organization=org)
        # Queryset updates: no save hooks and no cascade to the workspace row.
        if state == "org_membership_inactive":
            rows.update(is_active=False)
            assert rows.filter(is_active=False, deleted=False).count() == 1
        else:
            rows.update(deleted=True)
            assert rows.filter(is_active=True, deleted=True).count() == 1
        assert not rows.filter(is_active=True, deleted=False).exists()

    user.refresh_from_db()
    assert user.is_active is True
    assert user.organization_id == org.id
    assert WorkspaceMembership._base_manager.filter(
        user=user, workspace=workspace, is_active=True, deleted=False
    ).exists()
    if state == LEGACY_STATE:
        assert user.get_membership_level(org) is not None
    else:
        assert user.get_membership_level(org) is None
    return user


def _other_org(name="Other Listing Org"):
    from accounts.models.organization import Organization

    return Organization.objects.create(name=name)


def _org_row(user, organization, role, level, *, is_active=True):
    from accounts.models.organization_membership import OrganizationMembership

    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": is_active},
    )
    return membership


def _listed_ids(tool_name, result):
    if tool_name == "list_users":
        return {row["id"] for row in result.data["users"]}
    if tool_name == "list_org_members":
        return {row["id"] for row in result.data["members"]}
    return {row["user_id"] for row in result.data["members"]}


def _assert_not_found(result, user):
    assert result.is_error, result.content
    assert result.error_code == "NOT_FOUND"
    assert "Not Found" in result.content
    assert user.email not in result.content
    assert not result.data


# Listings that read the workspace row (round 1) and the organization-wide
# listings (base queryset of the organization's members).
LISTING_CALLS = [
    ("list_workspace_members", lambda ctx: {}),
    ("list_workspace_members", lambda ctx: {"workspace_id": str(ctx.workspace.id)}),
    ("list_users", lambda ctx: {"workspace_id": str(ctx.workspace.id)}),
    ("list_users", lambda ctx: {}),
    ("list_org_members", lambda ctx: {}),
]
LISTING_IDS = [
    "ws_members_default",
    "ws_members_explicit",
    "users_by_workspace",
    "users",
    "org_members",
]


@pytest.mark.parametrize("state", REMOVED_STATES)
@pytest.mark.parametrize(("tool_name", "params_for"), LISTING_CALLS, ids=LISTING_IDS)
def test_a_removed_member_is_not_listed(tool_context, tool_name, params_for, state):
    params = dict(params_for(tool_context), limit=100)
    before = run_tool(tool_name, params, tool_context)
    assert not before.is_error, before.content

    seat = _seat_without_org_membership(tool_context, state)

    result = run_tool(tool_name, params, tool_context)

    assert not result.is_error, result.content
    assert str(seat.id) not in _listed_ids(tool_name, result)
    assert seat.email not in result.content
    assert str(seat.id) not in str(result.data)
    assert result.data["total"] == before.data["total"]


@pytest.mark.parametrize(("tool_name", "params_for"), LISTING_CALLS, ids=LISTING_IDS)
def test_a_legacy_member_without_membership_rows_is_listed(
    tool_context, tool_name, params_for
):
    params = dict(params_for(tool_context), limit=100)
    before = run_tool(tool_name, params, tool_context)
    assert not before.is_error, before.content

    seat = _seat_without_org_membership(tool_context, LEGACY_STATE)

    result = run_tool(tool_name, params, tool_context)

    assert not result.is_error, result.content
    assert str(seat.id) in _listed_ids(tool_name, result)
    assert seat.email in result.content
    assert result.data["total"] == before.data["total"] + 1


@pytest.mark.parametrize("state", REMOVED_STATES)
def test_a_removed_member_profile_is_not_found(tool_context, state):
    seat = _seat_without_org_membership(tool_context, state)

    result = run_tool("get_user", {"user_id": str(seat.id)}, tool_context)

    _assert_not_found(result, seat)


@pytest.mark.parametrize("state", REMOVED_STATES)
def test_a_removed_member_permissions_are_not_found(tool_context, state):
    seat = _seat_without_org_membership(tool_context, state)

    result = run_tool("get_user_permissions", {"user_id": str(seat.id)}, tool_context)

    _assert_not_found(result, seat)


@pytest.mark.parametrize("state", REMOVED_STATES)
def test_a_removed_member_is_not_counted(tool_context, state):
    before = run_tool("get_organization", {}, tool_context)
    assert not before.is_error, before.content

    _seat_without_org_membership(tool_context, state)

    result = run_tool("get_organization", {}, tool_context)

    assert not result.is_error, result.content
    assert result.data["active_members"] == before.data["active_members"]
    assert result.data["total_members"] == before.data["total_members"]


@pytest.mark.parametrize("make", ["active", LEGACY_STATE])
def test_a_current_member_is_counted(tool_context, make):
    before = run_tool("get_organization", {}, tool_context)
    assert not before.is_error, before.content

    if make == "active":
        _active_member(tool_context)
    else:
        _seat_without_org_membership(tool_context, LEGACY_STATE)

    result = run_tool("get_organization", {}, tool_context)

    assert not result.is_error, result.content
    assert result.data["active_members"] == before.data["active_members"] + 1
    assert result.data["total_members"] == before.data["total_members"] + 1


def test_a_legacy_member_profile_and_permissions_are_found(tool_context):
    from tfc.constants.roles import OrganizationRoles

    seat = _seat_without_org_membership(tool_context, LEGACY_STATE)

    profile = run_tool("get_user", {"user_id": str(seat.id)}, tool_context)
    assert not profile.is_error, profile.content
    assert profile.data["user"]["id"] == str(seat.id)
    assert profile.data["user"]["organization_role"] == OrganizationRoles.MEMBER
    assert profile.data["user"]["organization_memberships"] == []
    ws_rows = profile.data["user"]["workspace_memberships"]
    assert [row["workspace_id"] for row in ws_rows] == [str(tool_context.workspace.id)]

    perms = run_tool("get_user_permissions", {"user_id": str(seat.id)}, tool_context)
    assert not perms.is_error, perms.content
    assert perms.data["user_id"] == str(seat.id)


def test_active_members_are_still_listed_with_the_same_shape(tool_context):
    member = _active_member(tool_context)

    members = run_tool("list_workspace_members", {"limit": 100}, tool_context)
    assert not members.is_error, members.content
    assert set(members.data) == {"workspace_id", "workspace_name", "members", "total"}
    rows = {row["user_id"]: row for row in members.data["members"]}
    assert str(member.id) in rows
    assert str(tool_context.user.id) in rows
    assert set(rows[str(member.id)]) == {
        "user_id",
        "email",
        "name",
        "role",
        "invited_by",
    }
    assert rows[str(member.id)]["email"] == member.email
    assert member.email in members.content

    for params in ({"workspace_id": str(tool_context.workspace.id)}, {}):
        users = run_tool("list_users", dict(params, limit=100), tool_context)
        assert not users.is_error, users.content
        assert set(users.data) == {"users", "total"}
        user_rows = {row["id"]: row for row in users.data["users"]}
        assert str(member.id) in user_rows
        assert str(tool_context.user.id) in user_rows
        assert set(user_rows[str(member.id)]) == {
            "id",
            "email",
            "name",
            "role",
            "is_active",
            "last_login",
        }
        assert user_rows[str(member.id)]["role"] == "Member"
        assert member.email in users.content

    org_members = run_tool("list_org_members", {"limit": 100}, tool_context)
    assert not org_members.is_error, org_members.content
    assert set(org_members.data) == {"members", "total"}
    org_rows = {row["id"]: row for row in org_members.data["members"]}
    assert str(member.id) in org_rows
    assert str(tool_context.user.id) in org_rows
    assert set(org_rows[str(member.id)]) == {
        "id",
        "email",
        "name",
        "organization_role",
        "is_active",
        "last_login",
    }
    assert org_rows[str(member.id)]["organization_role"] == "Member"
    assert member.email in org_members.content

    profile = run_tool("get_user", {"user_id": str(member.id)}, tool_context)
    assert not profile.is_error, profile.content
    assert set(profile.data["user"]) == {
        "id",
        "email",
        "name",
        "organization_role",
        "is_active",
        "is_staff",
        "last_login",
        "created_at",
        "workspace_memberships",
        "organization_memberships",
    }
    ws_rows = profile.data["user"]["workspace_memberships"]
    assert [row["workspace_id"] for row in ws_rows] == [str(tool_context.workspace.id)]
    assert set(ws_rows[0]) == {"workspace_id", "workspace_name", "role"}

    perms = run_tool("get_user_permissions", {"user_id": str(member.id)}, tool_context)
    assert not perms.is_error, perms.content
    assert perms.data["user_id"] == str(member.id)


def test_a_profile_shows_only_this_organizations_membership(tool_context):
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    member = _active_member(tool_context)
    other_org = _other_org("Other Profile Org")
    _org_row(member, other_org, OrganizationRoles.ADMIN, Level.ADMIN)

    result = run_tool("get_user", {"user_id": str(member.id)}, tool_context)

    assert not result.is_error, result.content
    org_rows = result.data["user"]["organization_memberships"]
    assert len(org_rows) == 1
    assert set(org_rows[0]) == {"organization_id", "organization_name", "role"}
    assert org_rows[0]["organization_id"] == str(tool_context.organization.id)
    assert org_rows[0]["role"] == OrganizationRoles.MEMBER
    assert str(other_org.id) not in result.content
    assert str(other_org.id) not in str(result.data)
    assert other_org.name not in result.content
    assert other_org.name not in str(result.data)
    assert "Organization Memberships (1)" in result.content


def test_a_member_from_another_organization_shows_this_organizations_role(
    tool_context,
):
    """A member whose legacy link names another organization is a member here
    through this organization's row, shown with the role held here."""
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    before = run_tool("get_organization", {}, tool_context)
    assert not before.is_error, before.content

    home_org = _other_org("Home Org")
    home_inviter = User.objects.create_user(
        email=f"home-inviter-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="home-inviter",
        organization=home_org,
        organization_role=OrganizationRoles.OWNER,
    )
    _org_row(home_inviter, home_org, OrganizationRoles.OWNER, Level.OWNER)
    member = User.objects.create_user(
        email=f"multi-org-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="multi-org",
        organization=home_org,
        organization_role=OrganizationRoles.OWNER,
        invited_by=home_inviter,
    )
    _org_row(member, home_org, OrganizationRoles.OWNER, Level.OWNER)
    _org_row(member, tool_context.organization, OrganizationRoles.MEMBER, Level.MEMBER)
    assert member.get_membership_level(tool_context.organization) == Level.MEMBER

    profile = run_tool("get_user", {"user_id": str(member.id)}, tool_context)
    assert not profile.is_error, profile.content
    assert profile.data["user"]["organization_role"] == OrganizationRoles.MEMBER
    profile_orgs = profile.data["user"]["organization_memberships"]
    org_ids = [row["organization_id"] for row in profile_orgs]
    assert org_ids == [str(tool_context.organization.id)]
    assert home_org.name not in profile.content
    assert home_inviter.email not in profile.content

    users = run_tool("list_users", {"limit": 100}, tool_context)
    assert not users.is_error, users.content
    rows = {row["id"]: row for row in users.data["users"]}
    assert rows[str(member.id)]["role"] == OrganizationRoles.MEMBER

    owners = run_tool(
        "list_users", {"role": OrganizationRoles.OWNER, "limit": 100}, tool_context
    )
    assert not owners.is_error, owners.content
    assert str(member.id) not in {row["id"] for row in owners.data["users"]}

    org_members = run_tool("list_org_members", {"limit": 100}, tool_context)
    assert not org_members.is_error, org_members.content
    org_rows = {row["id"]: row for row in org_members.data["members"]}
    assert org_rows[str(member.id)]["organization_role"] == OrganizationRoles.MEMBER

    perms = run_tool("get_user_permissions", {"user_id": str(member.id)}, tool_context)
    assert not perms.is_error, perms.content
    assert perms.data["user_id"] == str(member.id)
    assert perms.data["organization_role"] == OrganizationRoles.MEMBER

    # Counted once here, as an active member.
    counts = run_tool("get_organization", {}, tool_context)
    assert not counts.is_error, counts.content
    assert counts.data["total_members"] == before.data["total_members"] + 1
    assert counts.data["active_members"] == before.data["active_members"] + 1

    # The home organization's inviter is not a member here.
    assert str(home_inviter.id) not in rows
    assert str(home_inviter.id) not in org_rows
    for tool_name in ("get_user", "get_user_permissions"):
        result = run_tool(tool_name, {"user_id": str(home_inviter.id)}, tool_context)
        _assert_not_found(result, home_inviter)


def _set_org_row_inviter(user, organization, inviter):
    from accounts.models.organization_membership import OrganizationMembership

    rows = OrganizationMembership._base_manager.filter(
        user=user, organization=organization, is_active=True, deleted=False
    )
    assert rows.update(invited_by=inviter) == 1


def test_a_profile_shows_the_inviter_recorded_on_this_organizations_membership(
    tool_context,
):
    inviter = _active_member(tool_context)
    member = _active_member(tool_context)
    _set_org_row_inviter(member, tool_context.organization, inviter)

    result = run_tool("get_user", {"user_id": str(member.id)}, tool_context)

    assert not result.is_error, result.content
    assert f"**Invited By:** {inviter.email}" in result.content


def test_a_profile_does_not_show_the_account_inviter_when_this_membership_has_none(
    tool_context,
):
    """The account's inviter brought the user into their home organization.
    It is not shown as the inviter here, even though that inviter is a member
    here too, when this organization's membership records no inviter."""
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    home_org = _other_org("Inviter Home Org")
    home_inviter = _active_member(tool_context)
    _org_row(home_inviter, home_org, OrganizationRoles.OWNER, Level.OWNER)
    assert home_inviter.get_membership_level(org) is not None
    member = User.objects.create_user(
        email=f"home-invited-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="home-invited",
        organization=home_org,
        organization_role=OrganizationRoles.MEMBER,
        invited_by=home_inviter,
    )
    _org_row(member, home_org, OrganizationRoles.MEMBER, Level.MEMBER)
    row_here = _org_row(member, org, OrganizationRoles.MEMBER, Level.MEMBER)
    row_here.refresh_from_db()
    assert row_here.invited_by_id is None
    member.refresh_from_db()
    assert member.invited_by_id == home_inviter.id
    assert member.get_membership_level(org) == Level.MEMBER

    result = run_tool("get_user", {"user_id": str(member.id)}, tool_context)

    assert not result.is_error, result.content
    assert home_inviter.email not in result.content
    assert "**Invited By:** —" in result.content


def test_a_legacy_member_profile_shows_the_account_inviter(tool_context):
    from accounts.models.user import User

    inviter = _active_member(tool_context)
    seat = _seat_without_org_membership(tool_context, LEGACY_STATE)
    User.objects.filter(pk=seat.pk).update(invited_by=inviter)

    result = run_tool("get_user", {"user_id": str(seat.id)}, tool_context)

    assert not result.is_error, result.content
    assert result.data["user"]["organization_memberships"] == []
    assert f"**Invited By:** {inviter.email}" in result.content


def test_a_profile_shows_the_account_inviter_when_a_home_membership_has_none(
    tool_context,
):
    """A membership backfilled without an inviter, for an account whose home
    organization is this one: the account's inviter is this organization's."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User

    org = tool_context.organization
    inviter = _active_member(tool_context)
    member = _active_member(tool_context)
    User.objects.filter(pk=member.pk).update(invited_by=inviter)
    row_here = OrganizationMembership._base_manager.get(
        user=member, organization=org, is_active=True, deleted=False
    )
    assert row_here.invited_by_id is None
    member.refresh_from_db()
    assert member.organization_id == org.id

    result = run_tool("get_user", {"user_id": str(member.id)}, tool_context)

    assert not result.is_error, result.content
    assert f"**Invited By:** {inviter.email}" in result.content


def _inviter_not_a_member(tool_context, state):
    """A user who is not a current member of the context organization:
    removed here (inactive or deleted row) or only in another organization."""
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    if state in REMOVED_STATES:
        inviter = _seat_without_org_membership(tool_context, state)
    else:
        other_org = _other_org("Inviter Only Org")
        inviter = User.objects.create_user(
            email=f"outside-inviter-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="outside-inviter",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        _org_row(inviter, other_org, OrganizationRoles.OWNER, Level.OWNER)
    assert inviter.get_membership_level(tool_context.organization) is None
    return inviter


INVITER_STATES = [*REMOVED_STATES, "other_org_only"]


def _assert_inviter_hidden(result, inviter):
    assert not result.is_error, result.content
    assert inviter.email not in result.content
    assert inviter.email not in str(result.data)
    assert "**Invited By:** —" in result.content


def test_a_founders_profile_does_not_credit_the_previous_organizations_inviter(user):
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from ai_tools.base import ToolContext
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    former_inviter = user
    old_org = former_inviter.organization
    founder = User.objects.create_user(
        email=f"founder-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="founder",
        organization=old_org,
        organization_role=OrganizationRoles.MEMBER,
        invited_by=former_inviter,
    )
    _org_row(founder, old_org, OrganizationRoles.MEMBER, Level.MEMBER, is_active=False)

    new_org = _other_org("Founder Org")
    founder.organization = new_org
    founder.organization_role = OrganizationRoles.OWNER
    founder.save(update_fields=["organization", "organization_role"])
    owner_row = _org_row(founder, new_org, OrganizationRoles.OWNER, Level.OWNER)
    assert owner_row.invited_by_id is None
    _org_row(former_inviter, new_org, OrganizationRoles.MEMBER, Level.MEMBER)
    workspace = Workspace.objects.create(
        name="Default Workspace", organization=new_org, created_by=founder
    )
    context = ToolContext(
        user=founder,
        organization=new_org,
        workspace=workspace,
        support_session=False,
    )

    result = run_tool("get_user", {"user_id": str(founder.id)}, context)

    _assert_inviter_hidden(result, former_inviter)


@pytest.mark.parametrize("inviter_state", INVITER_STATES)
def test_a_profile_hides_a_membership_inviter_who_is_not_a_member(
    tool_context, inviter_state
):
    inviter = _inviter_not_a_member(tool_context, inviter_state)
    member = _active_member(tool_context)
    _set_org_row_inviter(member, tool_context.organization, inviter)

    result = run_tool("get_user", {"user_id": str(member.id)}, tool_context)

    _assert_inviter_hidden(result, inviter)


@pytest.mark.parametrize("inviter_state", INVITER_STATES)
def test_a_legacy_member_profile_hides_an_account_inviter_who_is_not_a_member(
    tool_context, inviter_state
):
    from accounts.models.user import User

    inviter = _inviter_not_a_member(tool_context, inviter_state)
    seat = _seat_without_org_membership(tool_context, LEGACY_STATE)
    User.objects.filter(pk=seat.pk).update(invited_by=inviter)

    result = run_tool("get_user", {"user_id": str(seat.id)}, tool_context)

    assert result.data["user"]["organization_memberships"] == []
    _assert_inviter_hidden(result, inviter)


@pytest.mark.parametrize("inviter_state", INVITER_STATES)
def test_a_home_member_profile_hides_an_account_inviter_who_is_not_a_member(
    tool_context, inviter_state
):
    from accounts.models.user import User

    inviter = _inviter_not_a_member(tool_context, inviter_state)
    member = _active_member(tool_context)
    User.objects.filter(pk=member.pk).update(invited_by=inviter)

    result = run_tool("get_user", {"user_id": str(member.id)}, tool_context)

    _assert_inviter_hidden(result, inviter)


def _set_ws_row_inviter(user, workspace, inviter):
    from accounts.models.workspace import WorkspaceMembership

    rows = WorkspaceMembership._base_manager.filter(
        user=user, workspace=workspace, is_active=True, deleted=False
    )
    assert rows.update(invited_by=inviter) == 1


@pytest.mark.parametrize("inviter_state", INVITER_STATES)
def test_workspace_members_hide_an_inviter_who_is_not_a_member(
    tool_context, inviter_state
):
    from accounts.models.workspace import WorkspaceMembership

    workspace = tool_context.workspace
    outside_inviter = _inviter_not_a_member(tool_context, inviter_state)
    current_inviter = _active_member(tool_context)
    WorkspaceMembership._base_manager.filter(
        user=current_inviter, workspace=workspace
    ).delete()
    hidden = _active_member(tool_context)
    shown = _active_member(tool_context)
    _set_ws_row_inviter(hidden, workspace, outside_inviter)
    _set_ws_row_inviter(shown, workspace, current_inviter)

    result = run_tool("list_workspace_members", {"limit": 100}, tool_context)

    assert not result.is_error, result.content
    rows = {row["user_id"]: row for row in result.data["members"]}
    assert rows[str(hidden.id)]["invited_by"] == "—"
    assert str(current_inviter.id) not in rows
    assert rows[str(shown.id)]["invited_by"] == current_inviter.email
    assert str(outside_inviter.id) not in rows
    assert outside_inviter.email not in result.content
    assert outside_inviter.email not in str(result.data)


def test_no_organization_has_no_members(db):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from ai_tools.tools.users._membership import org_member_user_ids
    from tfc.constants.roles import OrganizationRoles

    no_org = User.objects.create_user(
        email=f"no-org-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="no-org-member",
        organization=None,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership._base_manager.filter(user=no_org).delete()
    assert not OrganizationMembership._base_manager.filter(user=no_org).exists()
    no_org.refresh_from_db()
    assert no_org.organization_id is None

    assert not org_member_user_ids(None).exists()


def test_the_member_rule_matches_get_membership_level(tool_context):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from ai_tools.tools.users._membership import org_member_user_ids
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    other_org = _other_org("Parity Org")

    def _user(prefix, home):
        user = User.objects.create_user(
            email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name=prefix,
            organization=home,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership._base_manager.filter(user=user).delete()
        return user

    users = [
        tool_context.user,
        _active_member(tool_context),
        *(_seat_without_org_membership(tool_context, s) for s in SEAT_STATES),
    ]
    # Only a member of another organization.
    only_other = _user("only-other", other_org)
    _org_row(only_other, other_org, OrganizationRoles.MEMBER, Level.MEMBER)
    # Linked here by the legacy FK, with rows only for another organization.
    linked_here_rows_elsewhere = _user("linked-here", org)
    _org_row(
        linked_here_rows_elsewhere, other_org, OrganizationRoles.MEMBER, Level.MEMBER
    )
    # Linked elsewhere, an active row here.
    linked_elsewhere_row_here = _user("row-here", other_org)
    _org_row(linked_elsewhere_row_here, org, OrganizationRoles.MEMBER, Level.MEMBER)
    # Linked elsewhere, an inactive row here.
    linked_elsewhere_removed = _user("removed-here", other_org)
    _org_row(
        linked_elsewhere_removed,
        org,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        is_active=False,
    )
    # Linked elsewhere, a deleted row here.
    linked_elsewhere_deleted = _user("deleted-here", other_org)
    _org_row(linked_elsewhere_deleted, org, OrganizationRoles.MEMBER, Level.MEMBER)
    assert (
        OrganizationMembership._base_manager.filter(
            user=linked_elsewhere_deleted, organization=org
        ).update(deleted=True)
        == 1
    )
    # No organization at all.
    no_org = _user("no-org", None)
    users += [
        only_other,
        linked_here_rows_elsewhere,
        linked_elsewhere_row_here,
        linked_elsewhere_removed,
        linked_elsewhere_deleted,
        no_org,
    ]

    member_ids = set(org_member_user_ids(org).values_list("id", flat=True))
    member_ids_by_pk = set(org_member_user_ids(org.id).values_list("id", flat=True))
    assert member_ids == member_ids_by_pk

    for user in users:
        user.refresh_from_db()
        expected = user.get_membership_level(org) is not None
        assert (user.id in member_ids) is expected, user.email


def test_the_user_list_filters_only_by_workspaces_of_the_organization(tool_context):
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.roles import OrganizationRoles

    member = _active_member(tool_context)
    other_org = _other_org()
    other_workspace = Workspace.objects.create(
        name="Other Listing Workspace",
        organization=other_org,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=other_workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        is_active=True,
    )

    result = run_tool(
        "list_users", {"workspace_id": str(other_workspace.id)}, tool_context
    )

    assert not result.is_error, result.content
    assert result.data["users"] == []
    assert result.data["total"] == 0
    assert member.email not in result.content
