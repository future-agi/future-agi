"""Role and workspace scoping for the native list_api_keys tool."""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tests.conftest import run_tool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import SignedInClient

SECRET_KEYS_URL = "/accounts/key/get_secret_keys/"
LOGIN_URL = "/accounts/token/"
PASSWORD = "testpassword123"


def _make_user(
    organization,
    *,
    org_role=OrganizationRoles.MEMBER,
    org_level=Level.MEMBER,
    ws_grants=(),
    prefix="keys-tool",
):
    user = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=prefix,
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
    org = Organization.objects.create(name=f"Keys Org {uuid.uuid4().hex[:6]}")
    owner = _make_user(
        org,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        prefix="keys-owner",
    )
    admin = _make_user(
        org,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        prefix="keys-admin",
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
    )
    member_b = _make_user(
        org,
        ws_grants=[
            (ws_b, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="member-b",
    )
    default_member = _make_user(
        org,
        ws_grants=[
            (default_ws, OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        ],
        prefix="default-member",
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
        minted_by=owner,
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
    deleted_key_a = OrgApiKey.no_workspace_objects.create(
        name="soft-deleted-key-ws-a",
        organization=org,
        workspace=ws_a,
        type="user",
        user=member_a,
    )
    OrgApiKey.no_workspace_objects.filter(id=deleted_key_a.id).update(deleted=True)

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
        deleted_key_a=deleted_key_a,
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

    for viewer, ws in (
        (env.ws_viewer_a, env.ws_a),
        (env.org_viewer, env.ws_a),
        (env.org_viewer, None),
    ):
        result = run_tool("list_api_keys", {}, _ctx(viewer, env.org, ws))
        assert result.is_error is True
        assert result.error_code == "PERMISSION_DENIED"
        assert result.data is None
        assert "Viewers can't see API keys." in result.content
        for marker in secret_markers:
            assert marker not in result.content

    rest_resp = _jwt_client(env.ws_viewer_a, env.org, env.ws_a).get(SECRET_KEYS_URL)
    assert rest_resp.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_writable_member_matches_rest_inventory_and_excludes_sibling_keys(key_env):
    env = key_env
    result = run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, env.ws_a))

    assert not result.is_error, result.content
    tool_ids = {row["id"] for row in result.data["api_keys"]}
    expected_ids = {str(env.key_a.id), str(env.coding_agent_key.id)}
    assert tool_ids == expected_ids
    assert result.data["total"] == len(expected_ids)

    for hidden in (
        env.key_b,
        env.system_key,
        env.ingest_key,
        env.platform_emit_key,
        env.deleted_key_a,
    ):
        assert str(hidden.id) not in tool_ids
        assert hidden.name not in result.content
        assert hidden.api_key[:8] not in result.content

    rest_resp = _jwt_client(env.member_a, env.org, env.ws_a).get(SECRET_KEYS_URL)
    assert rest_resp.status_code == status.HTTP_200_OK, rest_resp.content
    rest_payload = rest_resp.json()["result"]
    rest_ids = {row["id"] for row in rest_payload["table"]}
    assert rest_ids == tool_ids
    assert rest_payload["metadata"]["total_rows"] == result.data["total"]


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

    result = run_tool(
        "list_api_keys", {}, _ctx(env.default_member, env.org, env.default_ws)
    )
    assert not result.is_error, result.content
    tool_ids = {row["id"] for row in result.data["api_keys"]}
    expected_ids = {
        str(key_default.id),
        str(env.system_key.id),
        str(env.coding_agent_key.id),
    }
    assert tool_ids == expected_ids
    assert result.data["total"] == len(expected_ids)
    assert env.key_a.name not in result.content
    assert env.key_b.name not in result.content

    rest_client = _jwt_client(env.default_member, env.org, env.default_ws)
    rest_resp = rest_client.get(SECRET_KEYS_URL)
    assert rest_resp.status_code == status.HTTP_200_OK, rest_resp.content
    rest_payload = rest_resp.json()["result"]
    assert {row["id"] for row in rest_payload["table"]} == tool_ids
    assert rest_payload["metadata"]["total_rows"] == result.data["total"]


@pytest.mark.django_db
def test_member_without_workspace_seat_or_workspace_is_denied(key_env):
    env = key_env

    wrong_ws = run_tool("list_api_keys", {}, _ctx(env.member_a, env.org, env.ws_b))
    assert wrong_ws.is_error is True
    assert wrong_ws.error_code == "PERMISSION_DENIED"
    assert wrong_ws.data is None
    assert env.key_b.name not in wrong_ws.content

    no_ws = run_tool("list_api_keys", {}, _ctx(env.seatless_member, env.org, None))
    assert no_ws.is_error is True
    assert no_ws.error_code == "PERMISSION_DENIED"
    assert no_ws.data is None
    assert env.key_a.name not in no_ws.content
    assert env.key_b.name not in no_ws.content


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
    admin_ids = {row["id"] for row in admin_ws_a.data["api_keys"]}
    assert admin_ids == {str(env.key_a.id), str(env.coding_agent_key.id)}

    owner_all = run_tool("list_api_keys", {}, _ctx(env.owner, env.org, None))
    assert not owner_all.is_error, owner_all.content
    owner_ids = {row["id"] for row in owner_all.data["api_keys"]}
    assert owner_ids == {
        str(env.key_a.id),
        str(env.key_b.id),
        str(env.coding_agent_key.id),
        str(env.system_key.id),
    }
    assert str(other_key.id) not in owner_ids
    assert other_key.name not in owner_all.content


@pytest.mark.django_db
def test_key_type_filter_preserves_workspace_scope_and_platform_exclusions(key_env):
    env = key_env

    user_keys = run_tool(
        "list_api_keys", {"key_type": "user"}, _ctx(env.member_a, env.org, env.ws_a)
    )
    assert not user_keys.is_error, user_keys.content
    assert [row["id"] for row in user_keys.data["api_keys"]] == [str(env.key_a.id)]
    assert user_keys.data["total"] == 1

    coding_keys = run_tool(
        "list_api_keys",
        {"key_type": "coding_agent"},
        _ctx(env.member_a, env.org, env.ws_a),
    )
    assert not coding_keys.is_error, coding_keys.content
    coding_ids = [row["id"] for row in coding_keys.data["api_keys"]]
    assert coding_ids == [str(env.coding_agent_key.id)]

    emit_keys = run_tool(
        "list_api_keys",
        {"key_type": "platform_emit"},
        _ctx(env.member_a, env.org, env.ws_a),
    )
    assert not emit_keys.is_error, emit_keys.content
    assert emit_keys.data["api_keys"] == []
    assert emit_keys.data["total"] == 0
