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
    invite = OrganizationInvite.objects.filter(
        organization=tool_context.organization,
        target_email=email,
        status=InviteStatus.PENDING,
    ).first()
    # The call creates no account: the delivery task does, after commit,
    # and it stays inactive until the accept.
    assert not User.objects.filter(email=email).exists()
    if allowed:
        assert invite is not None
        assert invite.level == Level.from_string(invited_role)
    else:
        assert "role above your own" in result.content
        assert invite is None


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


# ===================================================================
# WRITE TOOLS: invites wait for the invitee's accept
# ===================================================================

ACCEPT_PASSWORD = "Fresh-Pass-4821!"


def _pending_invite(organization, email):
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite

    return OrganizationInvite.objects.filter(
        organization=organization,
        target_email=email,
        status=InviteStatus.PENDING,
    ).first()


def _rows_here(account, organization):
    """``account``'s organization and workspace rows in ``organization``."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    return (
        OrganizationMembership._base_manager.filter(
            user=account, organization=organization
        ),
        WorkspaceMembership._base_manager.filter(
            user=account, workspace__organization=organization
        ),
    )


def _invite_through_the_assistant(context, params, mocker, capture):
    """Run invite_users, then its queued delivery as the worker would.
    Returns the result, the mails sent and the delivery's arguments."""
    from accounts.services import address_invite

    sent = []
    mocker.patch.object(
        address_invite, "email_helper", side_effect=lambda *a, **k: sent.append(a)
    )
    start = mocker.patch("tfc.temporal.drop_in.start_activity")
    with capture(execute=False) as callbacks:
        result = run_tool("invite_users", params, context)
    # Nothing is queued before the call's writes are committed.
    assert not start.called
    for callback in callbacks:
        callback()
    for call in start.call_args_list:
        address_invite.deliver_address_invite(*call.kwargs["args"])
    return result, sent


def test_a_workspace_admin_below_org_admin_cannot_invite_through_the_assistant(
    tool_context,
):
    """The assistant's invite takes an organization Admin or Owner, as the
    organization invite endpoint's Admin path does; a Workspace Admin who is
    an organization Member is refused and nothing is written."""
    from accounts.models.user import User
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from ai_tools.base import ToolContext
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    ws_admin = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="tool-ws-admin",
    )
    context = ToolContext(
        user=ws_admin,
        organization=tool_context.organization,
        workspace=tool_context.workspace,
    )
    email = f"ws-admin-invitee-{uuid.uuid4().hex[:8]}@example.com"

    result = run_tool("invite_users", {"emails": [email]}, context)

    assert result.error_code == "PERMISSION_DENIED", result.content
    assert _pending_invite(tool_context.organization, email) is None
    assert not User.objects.filter(email=email).exists()


def test_an_admin_cannot_overwrite_an_owners_invite_through_the_assistant(
    tool_context,
):
    """An Owner's pending Admin invite: an Admin asking the assistant to
    change its level is refused, as the invite endpoint refuses an
    overwrite of an invite they do not outrank, and the invite stays as it
    is."""
    from accounts.models.organization_invite import OrganizationInvite
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    email = f"owner-invitee-{uuid.uuid4().hex[:8]}@example.com"
    owners = OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=email,
        level=Level.ADMIN,
        workspace_access=[
            {
                "workspace_id": str(tool_context.workspace.id),
                "level": Level.WORKSPACE_ADMIN,
            }
        ],
        invited_by=tool_context.user,
        sent_by_org_admin=True,
    )

    result = run_tool("invite_users", {"emails": [email], "role": "Member"}, actor)

    assert result.error_code == "PERMISSION_DENIED", result.content
    owners.refresh_from_db()
    assert (owners.level, owners.invited_by_id) == (Level.ADMIN, tool_context.user.id)


def test_the_assistant_invites_a_new_address_with_no_active_account_or_row(
    tool_context, mocker, django_capture_on_commit_callbacks
):
    """A new address gets a pending invite, at the requested level, and no
    account or row from the call. After commit, the delivery creates the
    inactive account the link needs, with no row anywhere, and mails the
    link bound to the invite; the person's accept through it turns the
    membership on."""
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from accounts.models.user import User
    from accounts.utils import invite_accept_token_matches
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level

    org = tool_context.organization
    email = f"assistant-new-{uuid.uuid4().hex[:8]}@example.com"

    result, sent = _invite_through_the_assistant(
        tool_context,
        {"emails": [email], "role": "Member"},
        mocker,
        django_capture_on_commit_callbacks,
    )

    assert not result.is_error, result.content
    assert [r["status"] for r in result.data["results"]] == ["invited"]
    invite = _pending_invite(org, email)
    assert (invite.level, invite.sent_by_org_admin) == (Level.MEMBER, True)
    account = User.objects.get(email=email)
    assert account.is_active is False
    assert account.organization_id is None
    org_rows, ws_rows = _rows_here(account, org)
    assert not org_rows.exists()
    assert not ws_rows.exists()
    [mail] = sent
    assert mail[1] == "member_invite.html"
    assert invite_accept_token_matches(account, invite, mail[2]["token"])

    uid = urlsafe_base64_encode(force_bytes(account.pk))
    activated = WorkspaceAwareAPIClient().post(
        f"/accounts/accept-invitation/{uid}/{mail[2]['token']}/",
        {"new_password": ACCEPT_PASSWORD, "repeat_password": ACCEPT_PASSWORD},
        format="json",
    )

    assert activated.status_code == status.HTTP_200_OK, activated.json()
    account.refresh_from_db()
    assert account.is_active is True
    assert account.get_membership_level(org) == Level.MEMBER
    assert ws_rows.filter(workspace=tool_context.workspace, is_active=True).exists()


@pytest.mark.parametrize("case", ["active_elsewhere", "removed_here"])
def test_the_assistant_invite_of_an_active_account_waits_for_its_accept(
    tool_context, mocker, django_capture_on_commit_callbacks, case
):
    """An account active in another organization, or a member removed here:
    the assistant writes a pending invite and no active row (a kept row
    stays off), and mails the link bound to the invite. A password sign-in
    alone accepts nothing; the link's token under that sign-in turns the
    membership on."""
    from accounts.models.organization_invite import InviteStatus
    from accounts.models.user import User
    from accounts.utils import invite_accept_token_matches
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level

    org = tool_context.organization
    if case == "active_elsewhere":
        # Never a member here: its only membership is another
        # organization's, and no legacy field names this one.
        account = User.objects.create_user(
            email=f"active-elsewhere-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="Active Elsewhere",
            is_active=True,
        )
        # Created with this organization in scope, so the post_save hook gave
        # it this one as its legacy organization; that is cleared here.
        User.objects.filter(pk=account.pk).update(organization=None)
        account.refresh_from_db()
        _second_organization_with_membership(account, membership_active=True)
    else:
        # Removed here: every row here kept, turned off.
        account = _member_in_the_organization(tool_context)
        org_rows, ws_rows = _rows_here(account, org)
        org_rows.update(is_active=False)
        ws_rows.update(is_active=False)

    result, sent = _invite_through_the_assistant(
        tool_context,
        {"emails": [account.email], "role": "workspace_viewer"},
        mocker,
        django_capture_on_commit_callbacks,
    )

    assert not result.is_error, result.content
    assert [r["status"] for r in result.data["results"]] == ["invited"]
    org_rows, ws_rows = _rows_here(account, org)
    assert not org_rows.filter(is_active=True).exists()
    assert not ws_rows.filter(is_active=True).exists()
    invite = _pending_invite(org, account.email)
    assert invite.sent_by_org_admin is True
    [mail] = sent
    assert mail[1] == "invite_user.html"
    token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
    assert invite_accept_token_matches(account, invite, token)

    client = WorkspaceAwareAPIClient()
    signed_in = client.post(
        "/accounts/token/",
        {"email": account.email, "password": "testpassword123"},
        format="json",
    )
    assert signed_in.status_code == status.HTTP_200_OK, signed_in.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {signed_in.json()['access']}")

    accepted = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )

    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert account.get_membership_level(org) == Level.VIEWER


def _an_invitee_who_has_not_joined(tool_context):
    """An account an Owner's invite created here, never active: inactive
    rows from the invite's dual write, and the pending invite."""
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    invitee = User.objects.create_user(
        email=f"not-joined-{uuid.uuid4().hex[:8]}@example.com",
        password="pendingpassword123",
        name="Not Joined",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
        invited_by=tool_context.user,
        is_active=False,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=invitee,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        invited_by=tool_context.user,
        is_active=False,
    )
    WorkspaceMembership._base_manager.create(
        workspace=tool_context.workspace,
        user=invitee,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_row,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=invitee.email,
        level=Level.ADMIN,
        workspace_access=[
            {
                "workspace_id": str(tool_context.workspace.id),
                "level": Level.WORKSPACE_ADMIN,
            }
        ],
        invited_by=tool_context.user,
        sent_by_org_admin=True,
    )
    return invitee, invite


def test_after_the_assistant_removes_an_invitee_the_link_no_longer_activates(
    tool_context,
):
    """The assistant's removal is the members endpoint's: the pending invite
    is cancelled before the rows are written, and the rows of an account
    never active go. The link mailed with the invite then activates
    nothing."""
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    from accounts.models.organization_invite import InviteStatus
    from conftest import WorkspaceAwareAPIClient

    org = tool_context.organization
    invitee, invite = _an_invitee_who_has_not_joined(tool_context)
    uid = urlsafe_base64_encode(force_bytes(invitee.pk))
    token = default_token_generator.make_token(invitee)

    result = run_tool("remove_user", {"user_id": str(invitee.id)}, tool_context)

    assert not result.is_error, result.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    org_rows, ws_rows = _rows_here(invitee, org)
    assert not org_rows.filter(deleted=False).exists()
    assert not ws_rows.filter(deleted=False).exists()

    opened = WorkspaceAwareAPIClient().post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": ACCEPT_PASSWORD, "repeat_password": ACCEPT_PASSWORD},
        format="json",
    )

    assert opened.status_code == status.HTTP_400_BAD_REQUEST, opened.json()
    invitee.refresh_from_db()
    assert invitee.is_active is False
    assert invitee.get_membership_level(org) is None


def test_the_assistant_removal_reads_both_ranks_again_under_the_locks(
    tool_context, monkeypatch
):
    """An Admin demoted after the assistant's first check and before its
    locks is seen under the locks: the removal is refused and the member's
    rows stay on."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)
    lock = User.lock_row

    def demote_then_lock(self):
        OrganizationMembership._base_manager.filter(
            user=actor.user, organization=org
        ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
        return lock(self)

    monkeypatch.setattr(User, "lock_row", demote_then_lock)

    result = run_tool("remove_user", {"user_id": str(target.id)}, actor)

    assert result.error_code == "PERMISSION_DENIED", result.content
    org_rows, ws_rows = _rows_here(target, org)
    assert org_rows.filter(is_active=True).exists()
    assert ws_rows.filter(is_active=True).exists()


def test_the_assistant_removal_locks_the_accounts_before_the_invites_and_rows(
    tool_context,
):
    """Lock order: the account rows, then the invite rows, then the
    membership rows."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User

    invitee, _invite = _an_invitee_who_has_not_joined(tool_context)
    account_table = f'"{User._meta.db_table}"'
    invite_table = f'"{OrganizationInvite._meta.db_table}"'
    membership_table = f'"{OrganizationMembership._meta.db_table}"'

    with CaptureQueriesContext(connection) as queries:
        result = run_tool("remove_user", {"user_id": str(invitee.id)}, tool_context)

    assert not result.is_error, result.content
    statements = [query["sql"] for query in queries.captured_queries]
    account_locks = [
        i
        for i, sql in enumerate(statements)
        if account_table in sql and "FOR NO KEY UPDATE" in sql
    ]
    invite_writes = [
        i
        for i, sql in enumerate(statements)
        if sql.startswith("UPDATE") and invite_table in sql
    ]
    row_writes = [
        i
        for i, sql in enumerate(statements)
        if sql.startswith("UPDATE") and membership_table in sql
    ]
    assert account_locks and invite_writes and row_writes, statements
    assert account_locks[0] < invite_writes[0] < row_writes[0], statements


def test_add_workspace_member_reads_the_membership_again_under_the_account_lock(
    tool_context, monkeypatch
):
    """A removal committed after the tool found the member and before it
    writes is seen under the account row lock: no workspace row is turned
    on for a member removed here."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership

    org = tool_context.organization
    target = _member_in_the_organization(tool_context)
    second = Workspace.objects.create(
        name=f"Second {uuid.uuid4().hex[:6]}",
        organization=org,
        is_active=True,
        created_by=tool_context.user,
    )
    lock = User.lock_row

    def remove_then_lock(self):
        OrganizationMembership._base_manager.filter(
            user=target, organization=org
        ).update(is_active=False)
        return lock(self)

    monkeypatch.setattr(User, "lock_row", remove_then_lock)

    result = run_tool(
        "add_workspace_member",
        {
            "workspace_id": str(second.id),
            "user_id": str(target.id),
            "role": "workspace_member",
        },
        tool_context,
    )

    assert result.error_code == "VALIDATION_ERROR", result.content
    assert not WorkspaceMembership._base_manager.filter(
        user=target, workspace=second, is_active=True
    ).exists()


# ===================================================================
# WRITE TOOLS: deactivate_user and remove_user take one removal path
# ===================================================================

REMOVAL_TOOLS = ["deactivate_user", "remove_user"]


def _owners_admin_invite(tool_context, email):
    """A pending invite here at Admin, with Workspace Admin access, that the
    Owner of ``tool_context`` sent to ``email``."""
    from accounts.models.organization_invite import OrganizationInvite
    from tfc.constants.levels import Level

    return OrganizationInvite.objects.create(
        organization=tool_context.organization,
        target_email=email,
        level=Level.ADMIN,
        workspace_access=[
            {
                "workspace_id": str(tool_context.workspace.id),
                "level": Level.WORKSPACE_ADMIN,
            }
        ],
        invited_by=tool_context.user,
        sent_by_org_admin=True,
    )


@pytest.mark.parametrize("tool_name", REMOVAL_TOOLS)
def test_after_the_assistant_takes_a_member_out_their_mailed_link_accepts_nothing(
    tool_context, tool_name
):
    """A member here, active in another organization too, with an invite
    still pending here whose link was mailed: the assistant's deactivation,
    as its removal, cancels that invite before the rows go off, so the
    link's token under the member's own sign-in no longer turns the
    membership back on. (Before, deactivate_user left the invite pending,
    and the token accepted.)"""
    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.utils import make_invite_accept_token
    from conftest import WorkspaceAwareAPIClient
    from tfc.constants.levels import Level

    org = tool_context.organization
    target = _member_in_the_organization(tool_context)
    _second_organization_with_membership(target, membership_active=True)
    invite = OrganizationInvite.objects.create(
        organization=org,
        target_email=target.email,
        level=Level.MEMBER,
        workspace_access=[
            {
                "workspace_id": str(tool_context.workspace.id),
                "level": Level.WORKSPACE_MEMBER,
            }
        ],
        invited_by=tool_context.user,
        sent_by_org_admin=True,
    )
    token = make_invite_accept_token(target, invite)

    result = run_tool(tool_name, {"user_id": str(target.id)}, tool_context)

    assert not result.is_error, result.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    org_rows, ws_rows = _rows_here(target, org)
    assert not org_rows.filter(is_active=True).exists()

    client = WorkspaceAwareAPIClient()
    signed_in = client.post(
        "/accounts/token/",
        {"email": target.email, "password": "testpassword123"},
        format="json",
    )
    assert signed_in.status_code == status.HTTP_200_OK, signed_in.json()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {signed_in.json()['access']}")

    opened = client.post(
        "/accounts/organization/invite/accept/", {"token": token}, format="json"
    )

    assert opened.status_code == status.HTTP_400_BAD_REQUEST, opened.json()
    assert not org_rows.filter(is_active=True).exists()
    assert not ws_rows.filter(is_active=True).exists()


@pytest.mark.parametrize("tool_name", REMOVAL_TOOLS)
def test_an_admin_cannot_take_out_the_invitee_of_an_owners_admin_invite(
    tool_context, tool_name
):
    """An Owner's Admin invite to someone who has not joined: their rows
    here are inactive, at Admin. An Admin asking the assistant to take them
    out is refused, as the members endpoint (the target's level read on
    every row here) and the invite cancel endpoint refuse it: the invite
    stays pending and the rows stay as they are. (Before, the level was read
    on active rows only, so the Admin cancelled the Owner's invite and the
    rows were dropped.)"""
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    invitee, invite = _an_invitee_who_has_not_joined(tool_context)

    result = run_tool(tool_name, {"user_id": str(invitee.id)}, actor)

    assert result.error_code == "PERMISSION_DENIED", result.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    org_rows, ws_rows = _rows_here(invitee, org)
    assert org_rows.filter(deleted=False, is_active=False).exists()
    assert ws_rows.filter(deleted=False, is_active=False).exists()


@pytest.mark.parametrize("tool_name", REMOVAL_TOOLS)
def test_an_admin_cannot_take_out_an_active_admin_through_the_assistant(
    tool_context, tool_name
):
    """An Admin may take out only a member below their own level, as on the
    members endpoint: another active Admin is refused, and stays on."""
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    peer = _member_in_the_organization(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )

    result = run_tool(tool_name, {"user_id": str(peer.id)}, actor)

    assert result.error_code == "PERMISSION_DENIED", result.content
    peer.refresh_from_db()
    assert peer.is_active is True
    org_rows, ws_rows = _rows_here(peer, org)
    assert org_rows.filter(is_active=True).exists()
    assert ws_rows.filter(is_active=True).exists()


@pytest.mark.parametrize("tool_name", REMOVAL_TOOLS)
def test_an_admin_cannot_cancel_an_owners_invite_by_taking_out_a_member(
    tool_context, tool_name
):
    """A Member here with an Owner's Admin invite still pending: the Admin
    outranks the Member, but may not cancel that invite (the invite cancel
    endpoint refuses it). The assistant refuses the whole call: the invite
    stays pending, and the member's rows and account stay on."""
    from accounts.models.organization_invite import InviteStatus
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org = tool_context.organization
    actor = _acting_context(
        tool_context, legacy_role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    target = _member_in_the_organization(tool_context)
    invite = _owners_admin_invite(tool_context, target.email)

    result = run_tool(tool_name, {"user_id": str(target.id)}, actor)

    assert result.error_code == "PERMISSION_DENIED", result.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    target.refresh_from_db()
    assert target.is_active is True
    org_rows, ws_rows = _rows_here(target, org)
    assert org_rows.filter(is_active=True).exists()
    assert ws_rows.filter(is_active=True).exists()
