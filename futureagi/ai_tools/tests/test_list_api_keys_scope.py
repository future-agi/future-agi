"""Role, workspace, and output-field scoping for the native list_api_keys tool."""

import json
import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from ai_tools.tools.users._membership import SUPPORT_SESSION_MESSAGE
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import SignedInClient

SECRET_KEYS_URL = "/accounts/key/get_secret_keys/"
LOGIN_URL = "/accounts/token/"
PASSWORD = "testpassword123"
NEUTRAL_DENIAL = "You do not have permission to see API keys."


def _make_user(
    organization,
    *,
    org_role=OrganizationRoles.MEMBER,
    org_level=Level.MEMBER,
    ws_grants=(),
    prefix="keys-tool",
    display_name=None,
):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=display_name or f"{prefix} display",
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


def _jwt_client(user, organization, workspace):
    """Real JWT client authenticated through POST /accounts/token/."""
    clear_workspace_context()
    client = SignedInClient()
    login = client.post(
        LOGIN_URL,
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _ctx(user, organization, workspace, *, support_session=False):
    clear_workspace_context()
    return ToolContext(
        user=user,
        organization=organization,
        workspace=workspace,
        support_session=support_session,
    )


def _assert_neutral_denial(result, hidden_markers):
    assert result.is_error is True
    assert result.error_code == "PERMISSION_DENIED"
    assert result.data is None
    assert result.content == f"**Permission Denied:** {NEUTRAL_DENIAL}"
    for marker in hidden_markers:
        assert marker not in result.content


@pytest.fixture
def key_env(db):
    clear_workspace_context()
    org = Organization.objects.create(name=f"Keys Org {uuid.uuid4().hex[:6]}")
    owner = _make_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="keys-owner",
        display_name="Org Owner Name",
    )
    admin = _make_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="keys-admin",
        display_name="Org Admin Name",
    )
    default_ws = Workspace.no_workspace_objects.create(
        name=f"Default WS {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    ws_a = Workspace.no_workspace_objects.create(
        name=f"Workspace A {uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=False,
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
    member_a = _make_user(
        org,
        ws_grants=[
            (ws_a, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="member-a",
        display_name="Member Alpha Name",
    )
    member_b = _make_user(
        org,
        ws_grants=[
            (ws_b, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="member-b",
        display_name="Member Beta Name",
    )
    default_member = _make_user(
        org,
        ws_grants=[
            (default_ws, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="default-member",
        display_name="Default Member Name",
    )
    ws_viewer_a = _make_user(
        org,
        ws_grants=[
            (ws_a, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
        ],
        prefix="ws-viewer-a",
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
    seatless_member = _make_user(org, ws_grants=[], prefix="seatless-member")

    key_a = OrgApiKey.no_workspace_objects.create(
        name="personal-key-ws-a",
        organization=org,
        workspace=ws_a,
        type="user",
        user=member_a,
    )
    key_b = OrgApiKey.no_workspace_objects.create(
        name="personal-key-ws-b",
        organization=org,
        workspace=ws_b,
        type="user",
        user=member_b,
    )
    coding_agent_key = OrgApiKey.no_workspace_objects.create(
        name="coding-agent-key-ws-b",
        organization=org,
        workspace=ws_b,
        type="coding_agent",
        user=None,
        minted_by=member_b,
        simulation_environment_id=uuid.uuid4(),
    )
    system_key = OrgApiKey.no_workspace_objects.create(
        name="org-system-key",
        organization=org,
        workspace=None,
        type="system",
        user=None,
    )
    ingest_key = OrgApiKey.no_workspace_objects.create(
        name="sandbox-ingest-key",
        organization=org,
        workspace=ws_a,
        type="ingest",
        user=None,
        simulation_agent_id=uuid.uuid4(),
    )
    platform_emit_key = OrgApiKey.no_workspace_objects.create(
        name="platform-emit-key",
        organization=org,
        workspace=ws_a,
        type="platform_emit",
        user=None,
    )

    return SimpleNamespace(
        org=org,
        owner=owner,
        admin=admin,
        default_ws=default_ws,
        ws_a=ws_a,
        ws_b=ws_b,
        member_a=member_a,
        member_b=member_b,
        default_member=default_member,
        ws_viewer_a=ws_viewer_a,
        org_viewer=org_viewer,
        seatless_member=seatless_member,
        key_a=key_a,
        key_b=key_b,
        coding_agent_key=coding_agent_key,
        system_key=system_key,
        ingest_key=ingest_key,
        platform_emit_key=platform_emit_key,
    )


@pytest.mark.django_db
def test_workspace_viewer_and_org_viewer_are_denied_with_no_inventory(key_env):
    env = key_env
    secret_markers = [
        env.key_a.name,
        env.key_a.api_key[:8],
        env.key_b.name,
        env.key_b.api_key[:8],
        env.coding_agent_key.name,
        env.system_key.name,
    ]

    contents = set()
    for viewer, ws in (
        (env.ws_viewer_a, env.ws_a),
        (env.org_viewer, env.ws_a),
        (env.org_viewer, None),
    ):
        result = run_tool("list_api_keys", {}, _ctx(viewer, env.org, ws))
        _assert_neutral_denial(result, secret_markers)
        contents.add(result.content)
    assert len(contents) == 1

    rest_resp = _jwt_client(env.ws_viewer_a, env.org, env.ws_a).get(SECRET_KEYS_URL)
    assert rest_resp.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_writable_member_matches_rest_inventory_and_field_scope(key_env):
    env = key_env
    # Only Owner or Admin roles list API keys: a writable workspace member is
    # refused with the neutral denial and sees no inventory.
    _assert_neutral_denial(
        run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, env.ws_a)),
        [
            env.key_a.name,
            env.key_a.api_key[:8],
            env.key_b.name,
            env.coding_agent_key.name,
            env.system_key.name,
        ],
    )

    # An Admin with the same workspace context gets the workspace's inventory.
    result = run_tool("list_api_keys", {}, _ctx(env.admin, env.org, env.ws_a))

    assert not result.is_error, result.content
    rows_by_id = {row["id"]: row for row in result.data["api_keys"]}
    tool_ids = set(rows_by_id)
    expected_ids = {str(env.key_a.id), str(env.coding_agent_key.id)}
    assert tool_ids == expected_ids
    assert result.data["total"] == len(expected_ids)

    for hidden in (env.key_b, env.system_key, env.ingest_key, env.platform_emit_key):
        assert str(hidden.id) not in tool_ids
        assert hidden.name not in result.content
        assert hidden.api_key[:8] not in result.content

    # Workspace name appears only for in-scope workspaces; owner appears as
    # REST's display name, never an email address.
    assert rows_by_id[str(env.key_a.id)]["workspace"] == env.ws_a.name
    assert rows_by_id[str(env.coding_agent_key.id)]["workspace"] == "—"
    assert rows_by_id[str(env.key_a.id)]["user"] == env.member_a.name
    assert rows_by_id[str(env.coding_agent_key.id)]["user"] == env.member_b.name

    rendered = result.content + json.dumps(result.data)
    assert env.ws_b.name not in rendered
    assert env.member_a.email not in rendered
    assert env.member_b.email not in rendered
    assert env.owner.email not in rendered
    assert env.admin.email not in rendered

    rest_resp = _jwt_client(env.admin, env.org, env.ws_a).get(SECRET_KEYS_URL)
    assert rest_resp.status_code == status.HTTP_200_OK, rest_resp.content
    rest_payload = rest_resp.json()["result"]
    rest_by_id = {row["id"]: row for row in rest_payload["table"]}
    assert set(rest_by_id) == tool_ids
    assert rest_payload["metadata"]["total_rows"] == result.data["total"]
    for key_id, row in rows_by_id.items():
        assert row["user"] == (rest_by_id[key_id]["created_by"] or "—")


@pytest.mark.django_db
def test_default_workspace_member_matches_rest_and_excludes_sibling_personal_keys(
    key_env,
):
    env = key_env
    key_default = OrgApiKey.no_workspace_objects.create(
        name="personal-key-default",
        organization=env.org,
        workspace=env.default_ws,
        type="user",
        user=env.default_member,
    )

    _assert_neutral_denial(
        run_tool(
            "list_api_keys", {}, _ctx(env.default_member, env.org, env.default_ws)
        ),
        [key_default.name, env.system_key.name, env.coding_agent_key.name],
    )

    # An Admin with the same default-workspace context gets its inventory.
    result = run_tool("list_api_keys", {}, _ctx(env.admin, env.org, env.default_ws))
    assert not result.is_error, result.content
    rows_by_id = {row["id"]: row for row in result.data["api_keys"]}
    tool_ids = set(rows_by_id)
    expected_ids = {
        str(key_default.id),
        str(env.system_key.id),
        str(env.coding_agent_key.id),
    }
    assert tool_ids == expected_ids
    assert result.data["total"] == len(expected_ids)
    assert rows_by_id[str(key_default.id)]["workspace"] == env.default_ws.name
    assert rows_by_id[str(env.system_key.id)]["workspace"] == "—"
    assert rows_by_id[str(env.coding_agent_key.id)]["workspace"] == "—"

    rendered = result.content + json.dumps(result.data)
    assert env.key_a.name not in rendered
    assert env.key_b.name not in rendered
    assert env.ws_b.name not in rendered
    assert env.default_member.email not in rendered
    assert env.member_b.email not in rendered
    assert env.admin.email not in rendered

    rest_client = _jwt_client(env.admin, env.org, env.default_ws)
    rest_resp = rest_client.get(SECRET_KEYS_URL)
    assert rest_resp.status_code == status.HTTP_200_OK, rest_resp.content
    rest_payload = rest_resp.json()["result"]
    assert {row["id"] for row in rest_payload["table"]} == tool_ids
    assert rest_payload["metadata"]["total_rows"] == result.data["total"]


@pytest.mark.django_db
def test_member_without_workspace_seat_or_workspace_is_denied(key_env):
    env = key_env
    hidden = [env.key_a.name, env.key_b.name, env.coding_agent_key.name]

    wrong_ws = run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, env.ws_b))
    _assert_neutral_denial(wrong_ws, hidden)

    no_ws = run_tool("list_api_keys", {}, _ctx(env.seatless_member, env.org, None))
    _assert_neutral_denial(no_ws, hidden)

    # Both checks return the exact same neutral message without saying which failed.
    assert wrong_ws.content == no_ws.content


@pytest.mark.django_db
def test_no_org_context_is_denied_neutrally(key_env):
    env = key_env
    hidden = [env.key_a.name, env.key_b.name, env.coding_agent_key.name]

    for actor, ws in ((env.member_a, env.ws_a), (env.owner, None)):
        result = run_tool("list_api_keys", {}, _ctx(actor, None, ws))
        _assert_neutral_denial(result, hidden)


@pytest.mark.django_db
def test_unauthenticated_actor_is_denied_neutrally(key_env):
    env = key_env
    hidden = [env.key_a.name, env.key_b.name, env.coding_agent_key.name]

    for actor in (None, AnonymousUser()):
        result = run_tool("list_api_keys", {}, _ctx(actor, env.org, env.ws_a))
        _assert_neutral_denial(result, hidden)


@pytest.mark.django_db
def test_foreign_org_workspace_is_denied_neutrally(key_env):
    env = key_env
    hidden = [env.key_a.name, env.key_b.name, env.coding_agent_key.name]
    other_org = Organization.objects.create(name=f"Foreign Org {uuid.uuid4().hex[:6]}")
    other_ws = Workspace.no_workspace_objects.create(
        name=f"Foreign WS {uuid.uuid4().hex[:6]}",
        organization=other_org,
        is_default=False,
        is_active=True,
        created_by=env.owner,
    )
    # Give member_a a real writable seat in other_ws so is_read_only_user passes
    # and only the workspace.organization_id != org.id guard blocks the call.
    other_org_mem = OrganizationMembership.no_workspace_objects.create(
        user=env.member_a,
        organization=other_org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=env.member_a,
        workspace=other_ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=other_org_mem,
        is_active=True,
    )

    result = run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, other_ws))
    _assert_neutral_denial(result, hidden)


@pytest.mark.django_db
def test_deleted_workspace_is_denied_neutrally(key_env):
    env = key_env
    hidden = [env.key_a.name, env.key_b.name, env.coding_agent_key.name]
    deleted_ws = Workspace.no_workspace_objects.create(
        name=f"Deleted WS {uuid.uuid4().hex[:6]}",
        organization=env.org,
        is_default=False,
        is_active=True,
        created_by=env.owner,
    )
    org_mem_a = OrganizationMembership.no_workspace_objects.get(
        user=env.member_a, organization=env.org
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=env.member_a,
        workspace=deleted_ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_mem_a,
        is_active=True,
    )
    Workspace.no_workspace_objects.filter(id=deleted_ws.id).update(deleted=True)
    deleted_ws = Workspace.all_objects.get(id=deleted_ws.id)

    result = run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, deleted_ws))
    _assert_neutral_denial(result, hidden)


@pytest.mark.django_db
def test_inactive_workspace_is_denied_neutrally(key_env):
    env = key_env
    hidden = [env.key_a.name, env.key_b.name, env.coding_agent_key.name]
    inactive_ws = Workspace.no_workspace_objects.create(
        name=f"Inactive WS {uuid.uuid4().hex[:6]}",
        organization=env.org,
        is_default=False,
        is_active=False,
        created_by=env.owner,
    )
    org_mem_a = OrganizationMembership.no_workspace_objects.get(
        user=env.member_a, organization=env.org
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=env.member_a,
        workspace=inactive_ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_mem_a,
        is_active=True,
    )

    result = run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, inactive_ws))
    _assert_neutral_denial(result, hidden)


@pytest.mark.django_db
def test_org_admin_and_owner_respect_workspace_and_see_all_when_unselected(key_env):
    env = key_env
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    other_owner = _make_user(
        other_org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="other-keys-owner",
    )
    other_key = OrgApiKey.no_workspace_objects.create(
        name="other-org-key",
        organization=other_org,
        workspace=None,
        type="user",
        user=other_owner,
    )

    admin_ws_a = run_tool("list_api_keys", {}, _ctx(env.admin, env.org, env.ws_a))
    assert not admin_ws_a.is_error, admin_ws_a.content
    admin_rows = {row["id"]: row for row in admin_ws_a.data["api_keys"]}
    assert set(admin_rows) == {str(env.key_a.id), str(env.coding_agent_key.id)}
    assert admin_rows[str(env.key_a.id)]["workspace"] == env.ws_a.name
    assert admin_rows[str(env.coding_agent_key.id)]["workspace"] == "—"

    owner_all = run_tool("list_api_keys", {}, _ctx(env.owner, env.org, None))
    assert not owner_all.is_error, owner_all.content
    owner_rows = {row["id"]: row for row in owner_all.data["api_keys"]}
    assert set(owner_rows) == {
        str(env.key_a.id),
        str(env.key_b.id),
        str(env.coding_agent_key.id),
        str(env.system_key.id),
    }
    assert owner_rows[str(env.key_a.id)]["workspace"] == env.ws_a.name
    assert owner_rows[str(env.key_b.id)]["workspace"] == env.ws_b.name
    assert owner_rows[str(env.coding_agent_key.id)]["workspace"] == env.ws_b.name
    assert owner_rows[str(env.system_key.id)]["workspace"] == "—"
    assert str(other_key.id) not in owner_rows
    assert other_key.name not in owner_all.content


@pytest.mark.django_db
def test_key_type_filter_preserves_workspace_scope_and_platform_exclusions(key_env):
    env = key_env

    # A plain member is refused whatever key type it asks for.
    _assert_neutral_denial(
        run_tool(
            "list_api_keys",
            {"key_type": "user"},
            _ctx(env.member_a, env.org, env.ws_a),
        ),
        [env.key_a.name, env.key_a.api_key[:8]],
    )

    user_keys = run_tool(
        "list_api_keys", {"key_type": "user"}, _ctx(env.admin, env.org, env.ws_a)
    )
    assert not user_keys.is_error, user_keys.content
    assert [row["id"] for row in user_keys.data["api_keys"]] == [str(env.key_a.id)]
    assert user_keys.data["total"] == 1

    coding_keys = run_tool(
        "list_api_keys",
        {"key_type": "coding_agent"},
        _ctx(env.admin, env.org, env.ws_a),
    )
    assert not coding_keys.is_error, coding_keys.content
    coding_ids = [row["id"] for row in coding_keys.data["api_keys"]]
    assert coding_ids == [str(env.coding_agent_key.id)]

    emit_keys = run_tool(
        "list_api_keys",
        {"key_type": "platform_emit"},
        _ctx(env.admin, env.org, env.ws_a),
    )
    assert not emit_keys.is_error, emit_keys.content
    assert emit_keys.data["api_keys"] == []
    assert emit_keys.data["total"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "support_session",
    [True, None],
    ids=["support-session", "unset-support-session"],
)
def test_support_session_and_unset_are_refused(key_env, support_session):
    env = key_env
    # An Admin, who may list keys otherwise, is still refused in a support session.
    ctx = _ctx(env.admin, env.org, env.ws_a, support_session=support_session)

    result = run_tool("list_api_keys", {}, ctx)

    assert result.is_error is True
    assert result.error_code == "PERMISSION_DENIED"
    assert result.data is None
    assert SUPPORT_SESSION_MESSAGE in result.content
    for marker in (
        env.key_a.name,
        env.key_b.name,
        env.coding_agent_key.name,
        env.system_key.name,
        env.key_a.api_key[:8],
        env.ws_a.name,
        env.ws_b.name,
    ):
        assert marker not in result.content

    member = run_tool(
        "list_api_keys",
        {},
        _ctx(env.member_a, env.org, env.ws_a, support_session=False),
    )
    _assert_neutral_denial(member, [env.key_a.name, env.coding_agent_key.name])

    allowed = run_tool(
        "list_api_keys",
        {},
        _ctx(env.admin, env.org, env.ws_a, support_session=False),
    )
    assert not allowed.is_error, allowed.content
    allowed_ids = {row["id"] for row in allowed.data["api_keys"]}
    assert allowed_ids == {str(env.key_a.id), str(env.coding_agent_key.id)}
