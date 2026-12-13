"""Regression tests for persisting the invited workspace as the user's preferred
workspace during organization invitation acceptance."""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views.organization_selection import SwitchOrganizationView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context


def _make_org_and_admin(name_prefix="InvitePrefOrg"):
    org = Organization.objects.create(name=f"{name_prefix}-{uuid.uuid4().hex[:6]}")
    admin = User.objects.create_user(
        email=f"admin-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Admin User",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=admin,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    return org, admin


def _make_workspace(org, creator, name, *, is_default=False):
    return Workspace.objects.create(
        name=name,
        organization=org,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


@pytest.mark.django_db
class TestInviteAcceptPreferredWorkspace:
    def test_single_workspace_invite_persists_preference_and_replaces_stale_config(
        self,
    ):
        clear_workspace_context()
        org, admin = _make_org_and_admin("SingleInvite")
        other_ws = _make_workspace(org, admin, "Unrelated Default", is_default=True)
        invited_ws = _make_workspace(org, admin, "Target Workspace", is_default=False)

        invitee = User.objects.create_user(
            email=f"member-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="Invited Member",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
            config={
                "currentWorkspaceId": str(other_ws.id),
                "defaultWorkspaceId": str(other_ws.id),
                "emailOptOut": True,
            },
        )
        invite = OrganizationInvite.objects.create(
            organization=org,
            target_email=invitee.email,
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(invited_ws.id), "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=admin,
            status=InviteStatus.PENDING,
        )

        invite.accept(invitee)
        invitee.refresh_from_db()

        assert invitee.config["orgWorkspaceMap"][str(org.id)] == str(invited_ws.id)
        assert invitee.config["currentWorkspaceId"] == str(invited_ws.id)
        assert invitee.config["defaultWorkspaceId"] == str(invited_ws.id)
        assert invitee.config["emailOptOut"] is True

        auth_request = Request(APIRequestFactory().get("/accounts/workspaces/"))
        auth_request.auth_scope = SimpleNamespace(org_id=org.id)
        APIKeyAuthentication()._set_workspace_context(auth_request, invitee)
        assert auth_request.workspace is not None
        assert auth_request.workspace.id == invited_ws.id
        assert (
            SwitchOrganizationView()._resolve_workspace_for_org(invitee, org).id
            == invited_ws.id
        )

    def test_preserves_other_org_mappings_and_active_other_org_workspace(self):
        clear_workspace_context()
        org_a, admin_a = _make_org_and_admin("OrgA")
        ws_a = _make_workspace(org_a, admin_a, "Org A Primary", is_default=True)

        org_b, admin_b = _make_org_and_admin("OrgB")
        ws_b_default = _make_workspace(org_b, admin_b, "Org B Default", is_default=True)
        ws_b_invited = _make_workspace(
            org_b, admin_b, "Org B Invited", is_default=False
        )

        user = User.objects.create_user(
            email=f"multi-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="Multi Org Member",
            organization=org_a,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        org_a_mem, _ = OrganizationMembership.no_workspace_objects.update_or_create(
            user=user,
            organization=org_a,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )
        WorkspaceMembership.no_workspace_objects.update_or_create(
            workspace=ws_a,
            user=user,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": org_a_mem,
                "is_active": True,
            },
        )
        user.update_config(
            currentWorkspaceId=str(ws_a.id),
            defaultWorkspaceId=str(ws_a.id),
            orgWorkspaceMap={str(org_a.id): str(ws_a.id)},
        )

        invite = OrganizationInvite.objects.create(
            organization=org_b,
            target_email=user.email,
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(ws_b_invited.id), "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=admin_b,
            status=InviteStatus.PENDING,
        )
        invite.accept(user)
        user.refresh_from_db()

        assert user.config["orgWorkspaceMap"][str(org_a.id)] == str(ws_a.id)
        assert user.config["orgWorkspaceMap"][str(org_b.id)] == str(ws_b_invited.id)
        # Active Org A preference must stay untouched.
        assert user.config["currentWorkspaceId"] == str(ws_a.id)
        assert user.config["defaultWorkspaceId"] == str(ws_a.id)

        req_a = Request(APIRequestFactory().get("/accounts/workspaces/"))
        req_a.auth_scope = SimpleNamespace(org_id=org_a.id)
        APIKeyAuthentication()._set_workspace_context(req_a, user)
        assert req_a.workspace.id == ws_a.id

        req_b = Request(APIRequestFactory().get("/accounts/workspaces/"))
        req_b.auth_scope = SimpleNamespace(org_id=org_b.id)
        APIKeyAuthentication()._set_workspace_context(req_b, user)
        assert req_b.workspace.id == ws_b_invited.id
        assert (
            SwitchOrganizationView()._resolve_workspace_for_org(user, org_b).id
            == ws_b_invited.id
        )
        assert ws_b_default.id != ws_b_invited.id

    def test_does_not_overwrite_existing_valid_preference_for_same_org(self):
        clear_workspace_context()
        org, admin = _make_org_and_admin("KeepExisting")
        ws_existing = _make_workspace(org, admin, "Existing WS", is_default=False)
        ws_additional = _make_workspace(org, admin, "Additional WS", is_default=False)

        user = User.objects.create_user(
            email=f"existing-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="Existing Member",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        org_mem, _ = OrganizationMembership.no_workspace_objects.update_or_create(
            user=user,
            organization=org,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )
        WorkspaceMembership.no_workspace_objects.update_or_create(
            workspace=ws_existing,
            user=user,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": org_mem,
                "is_active": True,
            },
        )
        user.update_config(
            currentWorkspaceId=str(ws_existing.id),
            defaultWorkspaceId=str(ws_existing.id),
            orgWorkspaceMap={str(org.id): str(ws_existing.id)},
        )

        invite = OrganizationInvite.objects.create(
            organization=org,
            target_email=user.email,
            level=Level.MEMBER,
            workspace_access=[
                {
                    "workspace_id": str(ws_additional.id),
                    "level": Level.WORKSPACE_MEMBER,
                }
            ],
            invited_by=admin,
            status=InviteStatus.PENDING,
        )
        invite.accept(user)
        user.refresh_from_db()

        assert user.config["orgWorkspaceMap"][str(org.id)] == str(ws_existing.id)
        assert user.config["currentWorkspaceId"] == str(ws_existing.id)

    def test_multi_workspace_invite_selects_deterministically(self):
        clear_workspace_context()
        org, admin = _make_org_and_admin("MultiWS")
        ws_non_default = _make_workspace(org, admin, "Alpha", is_default=False)
        ws_default = _make_workspace(org, admin, "Beta Default", is_default=True)

        invitee = User.objects.create_user(
            email=f"multiws-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="Multi WS Member",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
            config={},
        )
        # List non-default first in workspace_access; default workspace should still win deterministically.
        invite = OrganizationInvite.objects.create(
            organization=org,
            target_email=invitee.email,
            level=Level.MEMBER,
            workspace_access=[
                {
                    "workspace_id": str(ws_non_default.id),
                    "level": Level.WORKSPACE_MEMBER,
                },
                {"workspace_id": str(ws_default.id), "level": Level.WORKSPACE_MEMBER},
            ],
            invited_by=admin,
            status=InviteStatus.PENDING,
        )
        invite.accept(invitee)
        invitee.refresh_from_db()

        assert invitee.config["orgWorkspaceMap"][str(org.id)] == str(ws_default.id)
        assert invitee.config["currentWorkspaceId"] == str(ws_default.id)
        assert invitee.config["defaultWorkspaceId"] == str(ws_default.id)

    def test_empty_workspace_access_leaves_config_untouched(self):
        clear_workspace_context()
        org, admin = _make_org_and_admin("EmptyWS")
        invitee = User.objects.create_user(
            email=f"emptyws-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="No WS Member",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
            config={"customFlag": "kept"},
        )
        invite = OrganizationInvite.objects.create(
            organization=org,
            target_email=invitee.email,
            level=Level.MEMBER,
            workspace_access=[],
            invited_by=admin,
            status=InviteStatus.PENDING,
        )
        invite.accept(invitee)
        invitee.refresh_from_db()

        assert invitee.config == {"customFlag": "kept"}
