"""Uniform responses for missing and unmanaged keys in revoke_api_key."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services import organization_access
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

PASSWORD = "testpassword123"


def _make_user(
    organization,
    *,
    org_role=OrganizationRoles.MEMBER,
    org_level=Level.MEMBER,
    ws_grants=(),
    prefix="revoke-tool",
):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=f"{prefix} user",
        organization=organization,
        organization_role=org_role,
    )
    org_membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    for ws, ws_role, ws_level in ws_grants:
        WorkspaceMembership.no_workspace_objects.create(
            user=user,
            workspace=ws,
            role=ws_role,
            level=ws_level,
            organization_membership=org_membership,
            is_active=True,
        )
    return user


def _ctx(user, organization, workspace):
    clear_workspace_context()
    return ToolContext(
        user=user,
        organization=organization,
        workspace=workspace,
        support_session=False,
    )


@pytest.fixture
def key_env(db):
    clear_workspace_context()
    org = Organization.objects.create(name=f"Revoke Org {uuid.uuid4().hex[:6]}")
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")

    owner = _make_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="revoke-owner",
    )
    admin = _make_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="revoke-admin",
    )
    other_owner = _make_user(
        other_org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="other-owner",
    )

    ws_a = Workspace.no_workspace_objects.create(
        name=f"Workspace A {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    ws_b = Workspace.no_workspace_objects.create(
        name=f"Workspace B {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    other_ws = Workspace.no_workspace_objects.create(
        name=f"Other WS {uuid.uuid4().hex[:6]}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )

    member_a = _make_user(
        org,
        ws_grants=[
            (ws_a, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="member-a",
    )
    ws_admin_member = _make_user(
        org,
        ws_grants=[
            (ws_a, OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
        ],
        prefix="ws-admin-member",
    )
    member_b = _make_user(
        org,
        ws_grants=[
            (ws_b, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="member-b",
    )
    ws_viewer = _make_user(
        org,
        ws_grants=[
            (ws_a, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
        ],
        prefix="ws-viewer",
    )
    org_viewer = _make_user(
        org,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_grants=[
            (ws_a, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
        ],
        prefix="org-viewer",
    )

    own_user_key = OrgApiKey.no_workspace_objects.create(
        name="member-a-user-key",
        organization=org,
        workspace=ws_a,
        type="user",
        user=member_a,
    )
    own_mcp_key = OrgApiKey.no_workspace_objects.create(
        name="member-a-mcp-key",
        organization=org,
        workspace=ws_a,
        type="mcp",
        user=member_a,
    )
    own_coding_agent_key = OrgApiKey.no_workspace_objects.create(
        name="member-a-coding-agent-key",
        organization=org,
        workspace=ws_a,
        type="coding_agent",
        user=None,
        minted_by=member_a,
        simulation_environment_id=uuid.uuid4(),
    )
    own_rl_trainer_key = OrgApiKey.no_workspace_objects.create(
        name="member-a-rl-trainer-key",
        organization=org,
        workspace=ws_a,
        type="rl_trainer",
        user=None,
        minted_by=member_a,
    )

    teammate_same_ws = OrgApiKey.no_workspace_objects.create(
        name="teammate-same-ws-key",
        organization=org,
        workspace=ws_a,
        type="user",
        user=member_b,
    )
    teammate_other_ws = OrgApiKey.no_workspace_objects.create(
        name="teammate-other-ws-key",
        organization=org,
        workspace=ws_b,
        type="user",
        user=member_b,
    )
    teammate_mcp = OrgApiKey.no_workspace_objects.create(
        name="teammate-mcp-key",
        organization=org,
        workspace=ws_b,
        type="mcp",
        user=member_b,
    )
    teammate_coding_agent = OrgApiKey.no_workspace_objects.create(
        name="teammate-coding-agent-key",
        organization=org,
        workspace=ws_b,
        type="coding_agent",
        user=None,
        minted_by=member_b,
        simulation_environment_id=uuid.uuid4(),
    )
    teammate_rl_trainer = OrgApiKey.no_workspace_objects.create(
        name="teammate-rl-trainer-key",
        organization=org,
        workspace=ws_b,
        type="rl_trainer",
        user=None,
        minted_by=member_b,
    )
    org_system = OrgApiKey.no_workspace_objects.create(
        name="org-system-key",
        organization=org,
        workspace=None,
        type="system",
        user=None,
    )
    sandbox_ingest = OrgApiKey.no_workspace_objects.create(
        name="sandbox-ingest-key",
        organization=org,
        workspace=ws_a,
        type="ingest",
        user=None,
        simulation_agent_id=uuid.uuid4(),
    )
    platform_emit = OrgApiKey.no_workspace_objects.create(
        name="platform-emit-key",
        organization=org,
        workspace=ws_a,
        type="platform_emit",
        user=None,
    )
    soft_deleted = OrgApiKey.no_workspace_objects.create(
        name="soft-deleted-key",
        organization=org,
        workspace=ws_a,
        type="user",
        user=member_b,
    )
    soft_deleted.deleted = True
    soft_deleted.deleted_at = timezone.now() - timedelta(minutes=5)
    soft_deleted.save(update_fields=["deleted", "deleted_at"])

    other_org_key = OrgApiKey.no_workspace_objects.create(
        name="foreign-org-key",
        organization=other_org,
        workspace=other_ws,
        type="user",
        user=other_owner,
    )

    yield SimpleNamespace(
        org=org,
        ws_a=ws_a,
        ws_b=ws_b,
        actors={
            "owner": owner,
            "admin": admin,
            "member_a": member_a,
            "ws_admin_member": ws_admin_member,
            "ws_viewer": ws_viewer,
            "org_viewer": org_viewer,
        },
        own_keys={
            "user": own_user_key,
            "mcp": own_mcp_key,
            "coding_agent": own_coding_agent_key,
            "rl_trainer": own_rl_trainer_key,
        },
        targets={
            "teammate_same_ws": teammate_same_ws,
            "teammate_other_ws": teammate_other_ws,
            "teammate_mcp": teammate_mcp,
            "teammate_coding_agent": teammate_coding_agent,
            "teammate_rl_trainer": teammate_rl_trainer,
            "org_system": org_system,
            "sandbox_ingest": sandbox_ingest,
            "platform_emit": platform_emit,
            "soft_deleted": soft_deleted,
            "other_org": other_org_key,
        },
    )
    clear_workspace_context()


@pytest.mark.parametrize(
    "actor_key",
    ["member_a", "ws_admin_member", "ws_viewer", "org_viewer"],
)
@pytest.mark.parametrize(
    "target_key_name",
    [
        "teammate_same_ws",
        "teammate_other_ws",
        "teammate_mcp",
        "teammate_coding_agent",
        "teammate_rl_trainer",
        "org_system",
        "sandbox_ingest",
        "platform_emit",
        "soft_deleted",
        "other_org",
    ],
)
def test_non_admin_gets_identical_answer_for_missing_and_unmanaged_keys(
    key_env, actor_key, target_key_name
):
    ctx = _ctx(key_env.actors[actor_key], key_env.org, key_env.ws_a)
    target = key_env.targets[target_key_name]
    missing_id = uuid.uuid4()

    with CaptureQueriesContext(connection) as missing_queries:
        missing_result = run_tool("revoke_api_key", {"key_id": str(missing_id)}, ctx)
    with CaptureQueriesContext(connection) as unmanaged_queries:
        unmanaged_result = run_tool("revoke_api_key", {"key_id": str(target.id)}, ctx)

    assert missing_result.is_error is True
    assert unmanaged_result.is_error is True
    assert missing_result.error_code == "PERMISSION_DENIED"
    assert unmanaged_result.error_code == missing_result.error_code
    assert unmanaged_result.content == missing_result.content
    assert unmanaged_result.data is None
    assert missing_result.data is None
    assert unmanaged_result == missing_result
    assert str(target.id) not in unmanaged_result.content
    assert target.name not in unmanaged_result.content

    unmanaged_sql = [q["sql"] for q in unmanaged_queries.captured_queries]
    assert len(unmanaged_sql) == len(missing_queries.captured_queries)
    assert not any("FOR UPDATE" in sql for sql in unmanaged_sql), unmanaged_sql
    assert not any(sql.startswith("UPDATE") for sql in unmanaged_sql), unmanaged_sql

    stored = OrgApiKey.all_objects.get(pk=target.pk)
    assert stored.enabled is True
    assert stored.deleted is (target_key_name == "soft_deleted")


@pytest.mark.parametrize("actor_key", ["admin", "owner"])
@pytest.mark.parametrize(
    "target_key_name",
    ["other_org", "platform_emit", "soft_deleted"],
)
def test_admin_gets_identical_answer_for_missing_and_out_of_scope_keys(
    key_env, actor_key, target_key_name
):
    ctx = _ctx(key_env.actors[actor_key], key_env.org, key_env.ws_a)
    target = key_env.targets[target_key_name]
    missing_id = uuid.uuid4()

    with CaptureQueriesContext(connection) as missing_queries:
        missing_result = run_tool("revoke_api_key", {"key_id": str(missing_id)}, ctx)
    with CaptureQueriesContext(connection) as target_queries:
        target_result = run_tool("revoke_api_key", {"key_id": str(target.id)}, ctx)

    assert missing_result.is_error is True
    assert target_result.is_error is True
    assert missing_result.error_code == "NOT_FOUND"
    assert target_result.error_code == missing_result.error_code
    assert "Not Found" in target_result.content
    assert target_result.content == missing_result.content
    assert target_result.data is None
    assert missing_result.data is None
    assert target_result == missing_result
    assert str(target.id) not in target_result.content
    assert target.name not in target_result.content

    target_sql = [q["sql"] for q in target_queries.captured_queries]
    assert len(target_sql) == len(missing_queries.captured_queries)
    assert not any("FOR UPDATE" in sql for sql in target_sql), target_sql
    assert not any(sql.startswith("UPDATE") for sql in target_sql), target_sql

    stored = OrgApiKey.all_objects.get(pk=target.pk)
    assert stored.enabled is True
    assert stored.deleted is (target_key_name == "soft_deleted")


def test_non_admin_concurrent_deletion_matches_missing_key_answer(key_env, mocker):
    ctx = _ctx(key_env.actors["member_a"], key_env.org, key_env.ws_a)
    own_key = key_env.own_keys["user"]
    deleted_at = timezone.now() - timedelta(minutes=2)
    missing_result = run_tool("revoke_api_key", {"key_id": str(uuid.uuid4())}, ctx)

    allow = organization_access.can_switch_key

    def delete_then_allow(*args, **kwargs):
        row = OrgApiKey.no_workspace_objects.get(pk=own_key.pk)
        row.deleted = True
        row.deleted_at = deleted_at
        row.save(update_fields=["deleted", "deleted_at"])
        return allow(*args, **kwargs)

    mocker.patch.object(
        organization_access, "can_switch_key", side_effect=delete_then_allow
    )

    result = run_tool("revoke_api_key", {"key_id": str(own_key.id)}, ctx)

    assert result.is_error is True
    assert result.error_code == "PERMISSION_DENIED"
    assert result == missing_result
    stored = OrgApiKey.all_objects.get(pk=own_key.pk)
    assert stored.deleted is True
    assert stored.deleted_at == deleted_at
    assert stored.enabled is True


@pytest.mark.parametrize("mode", ["no_org", "no_user", "anonymous_user"])
def test_missing_or_unauthenticated_context_returns_uniform_denial(key_env, mode):
    target = key_env.targets["teammate_same_ws"]
    if mode == "no_org":
        ctx = _ctx(key_env.actors["member_a"], None, key_env.ws_a)
    elif mode == "no_user":
        ctx = _ctx(None, key_env.org, key_env.ws_a)
    else:
        ctx = _ctx(AnonymousUser(), key_env.org, key_env.ws_a)

    missing_result = run_tool("revoke_api_key", {"key_id": str(uuid.uuid4())}, ctx)
    target_result = run_tool("revoke_api_key", {"key_id": str(target.id)}, ctx)

    assert missing_result.is_error is True
    assert target_result.is_error is True
    assert missing_result.error_code == "PERMISSION_DENIED"
    assert target_result == missing_result
    assert target_result.data is None
    stored = OrgApiKey.all_objects.get(pk=target.pk)
    assert stored.enabled is True


@pytest.mark.parametrize("own_kind", ["user", "mcp", "coding_agent", "rl_trainer"])
def test_creator_can_still_revoke_own_keys(key_env, own_kind):
    ctx = _ctx(key_env.actors["member_a"], key_env.org, key_env.ws_a)
    own_key = key_env.own_keys[own_kind]

    result = run_tool("revoke_api_key", {"key_id": str(own_key.id)}, ctx)

    assert not result.is_error, result.content
    assert result.data == {
        "key_id": str(own_key.id),
        "name": own_key.name,
        "type": own_key.type,
        "enabled": False,
    }
    own_key.refresh_from_db()
    assert own_key.enabled is False

    repeat = run_tool("revoke_api_key", {"key_id": str(own_key.id)}, ctx)
    assert repeat.is_error is True
    assert repeat.error_code == "PERMISSION_DENIED"


def test_admin_and_owner_can_still_revoke_organization_keys(key_env):
    admin_ctx = _ctx(key_env.actors["admin"], key_env.org, key_env.ws_a)
    teammate_key = key_env.targets["teammate_other_ws"]

    admin_result = run_tool(
        "revoke_api_key", {"key_id": str(teammate_key.id)}, admin_ctx
    )
    assert not admin_result.is_error, admin_result.content
    assert admin_result.data["enabled"] is False
    teammate_key.refresh_from_db()
    assert teammate_key.enabled is False

    owner_ctx = _ctx(key_env.actors["owner"], key_env.org, key_env.ws_a)
    system_key = key_env.targets["org_system"]

    owner_result = run_tool("revoke_api_key", {"key_id": str(system_key.id)}, owner_ctx)
    assert not owner_result.is_error, owner_result.content
    assert owner_result.data["enabled"] is False
    system_key.refresh_from_db()
    assert system_key.enabled is False
