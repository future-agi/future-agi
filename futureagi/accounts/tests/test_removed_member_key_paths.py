"""Tests for removed-member API key authentication across workspace role
mappings, organization reactivation after removal, and every organization-
removal path."""

import hashlib
import uuid
from unittest.mock import patch

import pytest
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_api_key_user import _header_auth
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"
MEMBER_REACTIVATE_URL = "/accounts/organization/members/reactivate/"
USER_DELETE_URL = "/accounts/user/delete/"
USER_DEACTIVATE_URL = "/accounts/user/deactivate/"


@pytest.fixture(autouse=True)
def _clear_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _auth(key: OrgApiKey):
    """Run OrgApiKeyAuthentication and always clear thread-local tenant state."""
    try:
        return _header_auth(key)
    finally:
        clear_workspace_context()


def _make_org_and_ws(prefix: str):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-Org-{suffix}")
    ws = Workspace.objects.create(name=f"{prefix}-WS-{suffix}", organization=org)
    return org, ws


def _digest(key: OrgApiKey) -> str:
    return hashlib.sha256(f"{key.api_key}:{key.secret_key}".encode()).hexdigest()


def _make_owner(org: Organization, ws: Workspace) -> User:
    owner = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Org Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=owner,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return owner


def _make_single_org_member(
    org: Organization,
    ws: Workspace,
    *,
    ws_role: str = OrganizationRoles.WORKSPACE_MEMBER,
    ws_level: int = Level.WORKSPACE_MEMBER,
) -> tuple[User, OrgApiKey]:
    member = User.objects.create_user(
        email=f"single-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Single Org Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=member,
        role=ws_role,
        level=ws_level,
        is_active=True,
    )
    key = OrgApiKey.no_workspace_objects.create(
        name="personal-single",
        organization=org,
        workspace=ws,
        user=member,
        type="user",
    )
    return member, key


def _make_dual_org_member(
    org_a: Organization,
    ws_a: Workspace,
    org_b: Organization,
    ws_b: Workspace,
    *,
    primary_org: Organization | None = None,
    ws_a_role: str = OrganizationRoles.WORKSPACE_MEMBER,
    ws_a_level: int = Level.WORKSPACE_MEMBER,
) -> tuple[User, OrgApiKey, OrgApiKey]:
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Dual Org Member",
        organization=primary_org or org_b,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    for org in (org_a, org_b):
        OrganizationMembership.no_workspace_objects.create(
            user=member,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_a,
        user=member,
        role=ws_a_role,
        level=ws_a_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_b,
        user=member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    key_a = OrgApiKey.no_workspace_objects.create(
        name="personal-a",
        organization=org_a,
        workspace=ws_a,
        user=member,
        type="user",
    )
    key_b = OrgApiKey.no_workspace_objects.create(
        name="personal-b",
        organization=org_b,
        workspace=ws_b,
        user=member,
        type="user",
    )
    return member, key_a, key_b


@pytest.mark.parametrize(
    "ws_role, ws_level",
    [
        (OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
        (OrganizationRoles.WORKSPACE_MEMBER, Level.WORKSPACE_MEMBER),
        (OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
    ],
)
def test_removed_member_key_refused_for_every_workspace_role_mapping(
    ws_role, ws_level, django_capture_on_commit_callbacks
):
    """Org removal refuses the removed member's personal keys on auth
    regardless of which workspace role mapping (admin, member, viewer) they
    held in that organization, while keeping another org's key working."""
    org_a, ws_a = _make_org_and_ws("RoleMapA")
    org_b, ws_b = _make_org_and_ws("RoleMapB")
    owner = _make_owner(org_a, ws_a)
    member, key_a, key_b = _make_dual_org_member(
        org_a,
        ws_a,
        org_b,
        ws_b,
        ws_a_role=ws_role,
        ws_a_level=ws_level,
    )

    assert _auth(key_a)[0].pk == member.pk
    assert _auth(key_b)[0].pk == member.pk

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url") as factory:
        conn = factory.return_value.__enter__.return_value
        with django_capture_on_commit_callbacks(execute=True):
            resp = client.delete(
                MEMBER_REMOVE_URL,
                {"user_id": str(member.id)},
                format="json",
            )
            assert resp.status_code == 200, resp.data
        published = {
            tuple(c.args)
            for c in (
                list(conn.publish.call_args_list)
                + list(conn.pipeline.return_value.publish.call_args_list)
            )
        }
        api_key_token = f"apikey:{hashlib.sha256(key_a.api_key.encode()).hexdigest()}"
        assert published >= {
            ("fi:auth:revoke", api_key_token),
            ("fi:auth:revoke", _digest(key_a)),
        }

    with pytest.raises(PermissionDenied):
        _auth(key_a)
    assert _auth(key_b)[0].pk == member.pk


def test_workspace_removal_disables_only_removed_workspace_key():
    """Removing a member from one workspace disables and refuses keys bound
    to that workspace while keeping keys in their remaining workspace valid."""
    org, ws_1 = _make_org_and_ws("WsRem")
    ws_2 = Workspace.objects.create(
        name=f"WsRem-WS2-{uuid.uuid4().hex[:8]}", organization=org
    )
    owner = _make_owner(org, ws_1)
    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws_2,
        user=owner,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    member = User.objects.create_user(
        email=f"wsmember-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123!",
        name="Multi-WS Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    for ws, role, level in (
        (ws_1, OrganizationRoles.WORKSPACE_ADMIN, Level.WORKSPACE_ADMIN),
        (ws_2, OrganizationRoles.WORKSPACE_VIEWER, Level.WORKSPACE_VIEWER),
    ):
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=member,
            role=role,
            level=level,
            is_active=True,
        )
    key_1 = OrgApiKey.no_workspace_objects.create(
        name="ws1-key",
        organization=org,
        workspace=ws_1,
        user=member,
        type="user",
    )
    key_2 = OrgApiKey.no_workspace_objects.create(
        name="ws2-key",
        organization=org,
        workspace=ws_2,
        user=member,
        type="user",
    )

    assert _auth(key_1)[0].pk == member.pk
    assert _auth(key_2)[0].pk == member.pk

    client = APIClient()
    client.force_authenticate(user=owner)
    resp = client.delete(
        f"/accounts/workspace/{ws_1.id}/members/remove/",
        {"user_id": str(member.id)},
        format="json",
    )
    assert resp.status_code == 200, resp.data

    key_1.refresh_from_db()
    key_2.refresh_from_db()
    assert key_1.enabled is False
    assert key_2.enabled is True
    with pytest.raises(AuthenticationFailed, match="^API key is disabled$"):
        _auth(key_1)
    assert _auth(key_2)[0].pk == member.pk


def test_org_reactivate_after_removal_restores_membership_and_key_auth(
    django_capture_on_commit_callbacks,
):
    """Removing a member from an organization refuses their personal API key
    while removed; organization Reactivate restores both the organization
    membership and key authentication without requiring a new key."""
    org, ws = _make_org_and_ws("SingleReact")
    owner = _make_owner(org, ws)
    member, key = _make_single_org_member(org, ws)

    assert _auth(key)[0].pk == member.pk

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url"):
        with django_capture_on_commit_callbacks(execute=True):
            remove_resp = client.delete(
                MEMBER_REMOVE_URL,
                {"user_id": str(member.id)},
                format="json",
            )
            assert remove_resp.status_code == 200, remove_resp.data

    with pytest.raises(PermissionDenied):
        _auth(key)

    reactivate_resp = client.post(
        MEMBER_REACTIVATE_URL,
        {"user_id": str(member.id)},
        format="json",
    )
    assert reactivate_resp.status_code == 200, reactivate_resp.data

    assert OrganizationMembership.no_workspace_objects.filter(
        user=member, organization=org, is_active=True
    ).exists()
    assert _auth(key)[0].pk == member.pk


@pytest.mark.parametrize(
    "path_kind",
    [
        "rbac_member_remove",
        "legacy_user_deactivate",
        "manage_team_delete",
    ],
)
def test_every_multi_org_removal_path_refuses_removed_org_keys_only(
    path_kind, django_capture_on_commit_callbacks
):
    """Every multi-org organization-removal endpoint refuses the member's
    personal keys in the removed organization while keeping keys in other
    organizations valid."""
    org_a, ws_a = _make_org_and_ws(f"PathA-{path_kind}")
    org_b, ws_b = _make_org_and_ws(f"PathB-{path_kind}")
    owner = _make_owner(org_a, ws_a)
    primary = org_a if path_kind.startswith("legacy_") else org_b
    member, key_a, key_b = _make_dual_org_member(
        org_a, ws_a, org_b, ws_b, primary_org=primary
    )

    assert _auth(key_a)[0].pk == member.pk
    assert _auth(key_b)[0].pk == member.pk

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url"):
        with django_capture_on_commit_callbacks(execute=True):
            if path_kind == "rbac_member_remove":
                resp = client.delete(
                    MEMBER_REMOVE_URL,
                    {"user_id": str(member.id)},
                    format="json",
                )
            elif path_kind == "legacy_user_deactivate":
                resp = client.post(
                    USER_DEACTIVATE_URL,
                    {"user_id": str(member.id)},
                    format="json",
                )
            else:
                resp = client.delete(f"/accounts/team/users/{member.id}/")
            assert resp.status_code == 200, resp.data

    with pytest.raises((AuthenticationFailed, PermissionDenied)):
        _auth(key_a)
    assert _auth(key_b)[0].pk == member.pk


def test_legacy_user_delete_path_refuses_removed_member_key(
    django_capture_on_commit_callbacks,
):
    """Legacy POST /accounts/user/delete/ removes a single-org member and
    refuses their personal API key immediately after removal."""
    org, ws = _make_org_and_ws("LegDel")
    owner = _make_owner(org, ws)
    member, key = _make_single_org_member(org, ws)

    assert _auth(key)[0].pk == member.pk

    client = APIClient()
    client.force_authenticate(user=owner)

    with patch("redis.Redis.from_url"):
        with django_capture_on_commit_callbacks(execute=True):
            resp = client.post(
                USER_DELETE_URL,
                {"user_id": str(member.id)},
                format="json",
            )
            assert resp.status_code == 200, resp.data

    with pytest.raises((AuthenticationFailed, PermissionDenied)):
        _auth(key)
