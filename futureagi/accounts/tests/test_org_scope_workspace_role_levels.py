"""
Organization-scope reads of workspace role strings.

Organization Admin and workspace admin share the integer 8. A workspace role
string held as an organization role (on an OrganizationMembership row, or on
the legacy User.organization_role field) must never read as organization
Admin. The same string on a WorkspaceMembership keeps its workspace level.
"""

import pytest
from django.contrib.auth import get_user_model
from rest_framework.request import Request as DRFRequest
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.permissions.rbac import IsOrganizationAdmin, IsOrganizationOwner
from tfc.permissions.utils import get_effective_workspace_level

User = get_user_model()

factory = APIRequestFactory()

# (role, stored level) shapes left on organization rows by older code and by
# the old data migration, which stored level 8 for "workspace_admin" only.
LEGACY_WORKSPACE_ROLE_SHAPES = [
    pytest.param("workspace_admin", None, id="db-value-null-level"),
    pytest.param("Workspace Admin", None, id="label-null-level"),
    pytest.param("workspace_admin", Level.ADMIN, id="db-value-stored-8"),
]


@pytest.fixture(autouse=True)
def _clear_ctx():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def org(db):
    return Organization.objects.create(name="Scope Org", display_name="Scope Org")


def _user(org, email, organization_role):
    return User.objects.create_user(
        email=email,
        password="testpass123",
        name=email.split("@")[0],
        organization=org,
        organization_role=organization_role,
    )


def _member(org, email, role, level):
    user = _user(org, email, role)
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=org, role=role, level=level, is_active=True
    )
    return user


def _membership(user, org):
    return OrganizationMembership.no_workspace_objects.get(user=user, organization=org)


def _request(user, org):
    drf_req = DRFRequest(factory.get("/test/"))
    drf_req.user = user
    set_workspace_context(organization=org, user=user)
    return drf_req


def _workspace(org, owner, name):
    return Workspace.objects.create(
        name=name,
        organization=org,
        is_default=False,
        is_active=True,
        created_by=owner,
    )


# ── Mapping ─────────────────────────────────────────────────────────────────


def test_org_mapping_caps_workspace_roles_below_admin():
    assert Level.ORG_STRING_TO_LEVEL == {
        "Owner": Level.OWNER,
        "Admin": Level.ADMIN,
        "Member": Level.MEMBER,
        "Viewer": Level.VIEWER,
        "workspace_admin": Level.MEMBER,
        "workspace_member": Level.MEMBER,
        "workspace_viewer": Level.VIEWER,
        "Workspace Admin": Level.MEMBER,
        "Workspace Member": Level.MEMBER,
        "Workspace Viewer": Level.VIEWER,
    }


def test_workspace_scope_mapping_unchanged():
    assert Level.STRING_TO_LEVEL["workspace_admin"] == Level.WORKSPACE_ADMIN
    assert Level.STRING_TO_LEVEL["Workspace Admin"] == Level.WORKSPACE_ADMIN
    assert Level.STRING_TO_LEVEL["workspace_member"] == Level.WORKSPACE_MEMBER
    assert Level.STRING_TO_LEVEL["workspace_viewer"] == Level.WORKSPACE_VIEWER


# ── Workspace role string on an organization membership row ─────────────────


@pytest.mark.django_db
class TestWorkspaceRoleOnOrgMembership:
    @pytest.mark.parametrize(("role", "level"), LEGACY_WORKSPACE_ROLE_SHAPES)
    def test_level_or_legacy_reads_member(self, org, role, level):
        user = _member(org, "legacy@test.com", role, level)
        assert _membership(user, org).level_or_legacy == Level.MEMBER

    @pytest.mark.parametrize(("role", "level"), LEGACY_WORKSPACE_ROLE_SHAPES)
    def test_get_membership_level_below_admin(self, org, role, level):
        user = _member(org, "legacy@test.com", role, level)
        assert user.get_membership_level(org) == Level.MEMBER
        assert user.get_membership_level(org) < Level.ADMIN

    @pytest.mark.parametrize(("role", "level"), LEGACY_WORKSPACE_ROLE_SHAPES)
    def test_is_organization_admin_denied(self, org, role, level):
        user = _member(org, "legacy@test.com", role, level)
        req = _request(user, org)
        assert IsOrganizationAdmin().has_permission(req, None) is False

    @pytest.mark.parametrize(("role", "level"), LEGACY_WORKSPACE_ROLE_SHAPES)
    def test_no_access_to_every_workspace(self, org, role, level):
        user = _member(org, "legacy@test.com", role, level)
        assert user.has_global_workspace_access(org) is False

    def test_stored_level_is_not_modified(self, org):
        user = _member(org, "legacy@test.com", "workspace_admin", Level.ADMIN)
        membership = _membership(user, org)
        assert membership.level_or_legacy == Level.MEMBER
        membership.refresh_from_db()
        assert membership.level == Level.ADMIN
        assert membership.role == "workspace_admin"

    def test_keeps_workspace_admin_only_where_granted(self, org):
        owner = _member(org, "owner@test.com", "Owner", Level.OWNER)
        granted = _workspace(org, owner, "Granted")
        other = _workspace(org, owner, "Other")
        user = _member(org, "legacy@test.com", "workspace_admin", Level.ADMIN)
        WorkspaceMembership.no_workspace_objects.create(
            workspace=granted,
            user=user,
            role="workspace_admin",
            level=Level.WORKSPACE_ADMIN,
            organization_membership=_membership(user, org),
            is_active=True,
        )

        assert (
            get_effective_workspace_level(user, granted.id, organization=org)
            == Level.WORKSPACE_ADMIN
        )
        assert get_effective_workspace_level(user, other.id, organization=org) is None

    def test_workspace_member_and_viewer_rows_keep_their_level(self, org):
        member = _member(org, "wsmember@test.com", "workspace_member", None)
        viewer = _member(org, "wsviewer@test.com", "workspace_viewer", None)
        assert _membership(member, org).level_or_legacy == Level.MEMBER
        assert _membership(viewer, org).level_or_legacy == Level.VIEWER


# ── Stored levels the old data migration never wrote are kept ───────────────


@pytest.mark.django_db
class TestLevelsSetAfterTheMigrationAreKept:
    """The read-time correction covers only ("workspace_admin", 8), the one
    pair the old migration wrote. Any other stored level was set later by a
    person and is returned as written."""

    def test_label_role_at_level_8_keeps_admin(self, org):
        user = _member(org, "label@test.com", "Workspace Admin", Level.ADMIN)
        assert _membership(user, org).level_or_legacy == Level.ADMIN
        req = _request(user, org)
        assert IsOrganizationAdmin().has_permission(req, None) is True

    @pytest.mark.parametrize("role", ["workspace_admin", "Workspace Admin"])
    def test_workspace_role_at_owner_level_keeps_owner(self, org, role):
        user = _member(org, "owner15@test.com", role, Level.OWNER)
        assert user.get_membership_level(org) == Level.OWNER
        req = _request(user, org)
        assert IsOrganizationOwner().has_permission(req, None) is True


# ── Legacy User.organization_role with no membership row ────────────────────


@pytest.mark.django_db
class TestLegacyOrganizationRoleFallback:
    @pytest.mark.parametrize("role", ["workspace_admin", "Workspace Admin"])
    def test_fallback_below_admin(self, org, role):
        user = _user(org, "fallback@test.com", role)
        assert user.get_membership_level(org) == Level.MEMBER
        assert user.get_membership_level(org) < Level.ADMIN

    def test_is_organization_admin_denied_without_row(self, org):
        user = _user(org, "fallback@test.com", "workspace_admin")
        req = _request(user, org)
        assert IsOrganizationAdmin().has_permission(req, None) is False

    @pytest.mark.parametrize(
        ("role", "expected"),
        [
            ("Owner", Level.OWNER),
            ("Admin", Level.ADMIN),
            ("Member", Level.MEMBER),
            ("Viewer", Level.VIEWER),
            (None, Level.VIEWER),
        ],
    )
    def test_fallback_org_roles_unchanged(self, org, role, expected):
        user = _user(org, "fallback@test.com", role)
        assert user.get_membership_level(org) == expected


# ── Controls: organization roles ────────────────────────────────────────────


@pytest.mark.django_db
class TestOrganizationRoleControls:
    @pytest.mark.parametrize("level", [Level.ADMIN, None])
    def test_admin_is_admin(self, org, level):
        user = _member(org, "admin@test.com", "Admin", level)
        assert user.get_membership_level(org) == Level.ADMIN
        req = _request(user, org)
        assert IsOrganizationAdmin().has_permission(req, None) is True
        assert user.has_global_workspace_access(org) is True

    @pytest.mark.parametrize("level", [Level.OWNER, None])
    def test_owner_is_owner(self, org, level):
        user = _member(org, "owner@test.com", "Owner", level)
        assert user.get_membership_level(org) == Level.OWNER
        req = _request(user, org)
        assert IsOrganizationOwner().has_permission(req, None) is True
        assert IsOrganizationAdmin().has_permission(req, None) is True

    @pytest.mark.parametrize("level", [Level.MEMBER, None])
    def test_member_is_member(self, org, level):
        user = _member(org, "member@test.com", "Member", level)
        assert user.get_membership_level(org) == Level.MEMBER
        req = _request(user, org)
        assert IsOrganizationAdmin().has_permission(req, None) is False


# ── Control: workspace scope keeps the workspace levels ─────────────────────


@pytest.mark.django_db
class TestWorkspaceScopeControl:
    def test_workspace_membership_keeps_workspace_admin(self, org):
        owner = _member(org, "owner@test.com", "Owner", Level.OWNER)
        workspace = _workspace(org, owner, "Team")
        user = _member(org, "wsadmin@test.com", "Viewer", Level.VIEWER)
        ws_row = WorkspaceMembership.no_workspace_objects.create(
            workspace=workspace,
            user=user,
            role="workspace_admin",
            organization_membership=_membership(user, org),
            is_active=True,
        )

        assert ws_row.level is None
        assert ws_row.level_or_legacy == Level.WORKSPACE_ADMIN
        assert (
            get_effective_workspace_level(user, workspace.id, organization=org)
            == Level.WORKSPACE_ADMIN
        )
