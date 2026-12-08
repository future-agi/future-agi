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
        )
        own_list = run_tool("list_organizations", {}, as_target)
        assert not own_list.is_error, own_list.content
        listed = {org["id"]: org for org in own_list.data["organizations"]}
        assert listed[str(other_org.id)]["role"] == OrganizationRoles.OWNER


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
    "Viewer": "workspace_viewer",
    "Workspace Admin": "workspace_admin",
    "Workspace Member": "workspace_member",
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


@pytest.mark.parametrize("role", ["superuser", "Workspace Owner", ""])
def test_an_invite_with_an_unknown_role_creates_nothing(tool_context, role):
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


@pytest.mark.parametrize("role", sorted(WORKSPACE_ROLE_VALUES))
def test_an_invite_accepts_each_known_role(tool_context, role):
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    email = f"invited-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email], "role": role}, actor)

    assert not result.is_error, result.content
    seat = WorkspaceMembership.no_workspace_objects.get(
        user__email=email, workspace=tool_context.workspace
    )
    expected = STORED_ROLE.get(role, role)
    assert (seat.role, seat.level) == (expected, Level.STRING_TO_LEVEL[expected])


@pytest.mark.parametrize("removed", [False, True])
def test_an_invite_as_viewer_takes_away_an_existing_admin_seat(tool_context, removed):
    """The seat's level moves with its role, for a current or a removed seat."""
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
    assert (seat.role, seat.level) == ("workspace_viewer", Level.WORKSPACE_VIEWER)
    assert (seat.is_active, seat.deleted) == (True, False)
    effective = get_effective_workspace_level(
        target, tool_context.workspace.id, organization=tool_context.organization
    )
    assert effective < Level.WORKSPACE_ADMIN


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
