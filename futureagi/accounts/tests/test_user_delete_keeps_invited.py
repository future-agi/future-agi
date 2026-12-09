"""Deleting an account or an organization keeps other people's accounts.

``invited_by`` on User, OrganizationMembership and WorkspaceMembership, and
the legacy ``User.organization``, are cleared when the row they point at goes
away; the accounts and memberships that pointed at it stay. The Django admin
does not delete accounts at all: staff untick "active" instead. Nor does it
delete organizations.
"""

import uuid
from unittest.mock import patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.db import models
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts.admin import CustomUserAdmin, OrganizationAdmin
from accounts.invite_tokens import invite_token_generator
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.audit import mute_audit_signals

MIGRATION = ("accounts", "0040_invited_by_and_user_organization_set_null")


def _account(label, **fields):
    return User.objects.create_user(
        email=f"{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name=label.title(),
        **fields,
    )


def _org_member(user, organization, *, invited_by=None, level=Level.MEMBER):
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=Level.LEVEL_TO_ORG_STRING[level],
        level=level,
        invited_by=invited_by,
        is_active=True,
    )


def _workspace_member(user, workspace, membership, *, invited_by=None):
    return WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        invited_by=invited_by,
        is_active=True,
    )


def _organization_with_workspace(label):
    """An organization, its owner and a workspace the owner created.

    The owner stays for the whole test, so the workspace never goes with a
    deleted account.
    """
    organization = Organization.objects.create(name=f"{label} Org")
    owner = _account(
        f"{label}-owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    _org_member(owner, organization, level=Level.OWNER)
    workspace = Workspace.objects.create(
        name=f"{label} Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    return organization, workspace


@pytest.mark.django_db
class TestDeletingAnAccount:
    def test_accounts_it_invited_stay(self):
        organization, workspace = _organization_with_workspace("keep")
        inviter = _account(
            "inviter",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
        )
        invitee = _account(
            "invitee",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=inviter,
        )
        invitee_org = _org_member(invitee, organization)
        invitee_ws = _workspace_member(invitee, workspace, invitee_org)
        # Invited in turn by the invitee: two steps away from the deleted row.
        second = _account(
            "second",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=invitee,
        )

        inviter.delete()

        assert not User.objects.filter(pk=inviter.pk).exists()
        invitee.refresh_from_db()
        assert invitee.invited_by_id is None
        assert invitee.organization_id == organization.pk
        second.refresh_from_db()
        assert second.invited_by_id == invitee.pk
        assert OrganizationMembership.no_workspace_objects.filter(
            pk=invitee_org.pk, is_active=True, deleted=False
        ).exists()
        assert WorkspaceMembership.no_workspace_objects.filter(
            pk=invitee_ws.pk, is_active=True, deleted=False
        ).exists()

    def test_memberships_it_granted_stay(self):
        organization, workspace = _organization_with_workspace("grant")
        inviter = _account(
            "granter",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
        )
        # A member whose own account belongs to another organization.
        home = Organization.objects.create(name="Home Org")
        member = _account(
            "member", organization=home, organization_role=OrganizationRoles.OWNER
        )
        org_membership = _org_member(member, organization, invited_by=inviter)
        ws_membership = _workspace_member(
            member, workspace, org_membership, invited_by=inviter
        )

        inviter.delete()

        org_membership.refresh_from_db()
        assert org_membership.invited_by_id is None
        assert org_membership.is_active is True
        assert org_membership.deleted is False
        ws_membership.refresh_from_db()
        assert ws_membership.invited_by_id is None
        assert ws_membership.is_active is True
        assert ws_membership.deleted is False
        member.refresh_from_db()
        assert member.organization_id == home.pk

    def test_workspaces_it_created_stay(self):
        organization = Organization.objects.create(name="Creator Org")
        creator = _account(
            "creator",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
        )
        workspace = Workspace.objects.create(
            name="Created Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=creator,
        )
        member = _account(
            "colleague",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        org_membership = _org_member(member, organization)
        ws_membership = _workspace_member(member, workspace, org_membership)

        creator.delete()

        workspace.refresh_from_db()
        assert workspace.created_by_id is None
        assert workspace.is_active is True
        ws_membership.refresh_from_db()
        assert ws_membership.is_active is True
        assert ws_membership.deleted is False


INVITE_URL = "/accounts/organization/invite/"


def _client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _invite(user, workspace, email):
    client = _client(user, workspace)
    try:
        with patch("accounts.views.rbac_views.send_invite_email"):
            return client.post(
                INVITE_URL,
                {
                    "emails": [email],
                    "org_level": Level.MEMBER,
                    "workspace_access": [
                        {
                            "workspace_id": str(workspace.id),
                            "level": Level.WORKSPACE_MEMBER,
                        }
                    ],
                },
                format="json",
            )
    finally:
        client.stop_workspace_injection()


def _pending_invitee_of_a_deleted_inviter(label):
    """An address an Admin invited, then the Admin's account was deleted
    before the invitee joined."""
    organization, workspace = _organization_with_workspace(label)
    inviter = _account(
        f"{label}-inviter",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    _org_member(inviter, organization, level=Level.ADMIN)
    email = f"{label}-invitee-{uuid.uuid4().hex[:8]}@futureagi.com"
    response = _invite(inviter, workspace, email)
    assert response.status_code == 200, response.json()
    invitee = User.objects.get(email=email)
    assert invitee.invited_by_id == inviter.pk
    assert invitee.is_active is False

    inviter.delete()

    invitee.refresh_from_db()
    assert invitee.invited_by_id is None
    return organization, workspace, invitee


@pytest.mark.django_db
class TestDeletingAnInviterOfSomeoneStillJoining:
    def test_the_invitee_is_still_waiting_to_join(self):
        _, _, invitee = _pending_invitee_of_a_deleted_inviter("waiting")

        assert invitee.ever_activated is False
        assert invitee.is_deactivated is False
        assert not User.objects.filter(User.ever_activated_q(), pk=invitee.pk).exists()

    def test_the_invitee_can_join_by_the_link(self):
        _, _, invitee = _pending_invitee_of_a_deleted_inviter("link")
        uid = urlsafe_base64_encode(force_bytes(invitee.pk))
        token = invite_token_generator.make_token(invitee)

        response = APIClient().post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": "Sunlit-Harbor-42", "repeat_password": "Sunlit-Harbor-42"},
            format="json",
        )

        assert response.status_code == 200, response.json()
        invitee.refresh_from_db()
        assert invitee.is_active is True

    def test_the_address_can_be_invited_again(self):
        organization, workspace, invitee = _pending_invitee_of_a_deleted_inviter(
            "again"
        )
        owner = OrganizationMembership.no_workspace_objects.get(
            organization=organization, level=Level.OWNER
        ).user

        response = _invite(owner, workspace, invitee.email)

        assert response.status_code == 200, response.json()
        result = response.json().get("result", response.json())
        assert invitee.email in result["invited"]


@pytest.mark.django_db
class TestDeletingAnOrganization:
    def test_an_account_whose_legacy_organization_it_was_stays(self):
        legacy = Organization.objects.create(name="Legacy Org")
        other, other_workspace = _organization_with_workspace("other")
        account = _account(
            "moved",
            organization=legacy,
            organization_role=OrganizationRoles.OWNER,
        )
        legacy_membership = _org_member(account, legacy, level=Level.OWNER)
        other_membership = _org_member(account, other)
        other_ws_membership = _workspace_member(
            account, other_workspace, other_membership
        )

        # The membership in the deleted organization goes with it; its delete
        # signal would write an audit row for that organization, so mute it.
        with mute_audit_signals():
            Organization.objects.filter(pk=legacy.pk).delete()

        account.refresh_from_db()
        assert account.organization_id is None
        assert account.is_active is True
        assert not OrganizationMembership.all_objects.filter(
            pk=legacy_membership.pk
        ).exists()
        assert OrganizationMembership.no_workspace_objects.filter(
            pk=other_membership.pk, is_active=True, deleted=False
        ).exists()
        assert WorkspaceMembership.no_workspace_objects.filter(
            pk=other_ws_membership.pk, is_active=True, deleted=False
        ).exists()
        assert account.can_access_organization(other)


@pytest.mark.django_db
class TestUserAdminDoesNotDelete:
    def _request(self):
        staff = _account("root", is_staff=True, is_superuser=True)
        request = RequestFactory().get("/admin/accounts/user/")
        request.user = staff
        return request, staff

    def test_delete_permission_is_off(self):
        request, staff = self._request()
        user_admin = CustomUserAdmin(User, AdminSite())

        assert user_admin.has_delete_permission(request) is False
        assert user_admin.has_delete_permission(request, staff) is False

    def test_bulk_delete_action_is_gone(self):
        request, _ = self._request()
        user_admin = CustomUserAdmin(User, AdminSite())

        assert "delete_selected" not in user_admin.get_actions(request)


@pytest.mark.django_db
class TestOrganizationAdminDoesNotDelete:
    def _request(self):
        staff = _account("org-root", is_staff=True, is_superuser=True)
        request = RequestFactory().get("/admin/accounts/organization/")
        request.user = staff
        return request

    def test_delete_permission_is_off(self):
        request = self._request()
        org_admin = OrganizationAdmin(Organization, AdminSite())
        organization = Organization.objects.create(name=f"kept-{uuid.uuid4().hex[:8]}")

        assert org_admin.has_delete_permission(request) is False
        assert org_admin.has_delete_permission(request, organization) is False

    def test_bulk_delete_action_is_gone(self):
        request = self._request()
        org_admin = OrganizationAdmin(Organization, AdminSite())

        assert "delete_selected" not in org_admin.get_actions(request)


class TestMigration:
    def test_accounts_migrations_have_one_leaf(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)

        assert "accounts" not in loader.detect_conflicts()
        assert MIGRATION in loader.graph.nodes

    def test_fields_clear_instead_of_cascading(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        operations = loader.graph.nodes[MIGRATION].operations
        altered = {
            (operation.model_name, operation.name): operation.field
            for operation in operations
        }

        assert set(altered) == {
            ("user", "invited_by"),
            ("user", "organization"),
            ("organizationmembership", "invited_by"),
            ("workspacemembership", "invited_by"),
            ("workspace", "created_by"),
        }
        for field in altered.values():
            assert field.remote_field.on_delete is models.SET_NULL
            assert field.null is True
        for model, name in (
            (User, "invited_by"),
            (User, "organization"),
            (OrganizationMembership, "invited_by"),
            (WorkspaceMembership, "invited_by"),
            (Workspace, "created_by"),
        ):
            field = model._meta.get_field(name)
            assert field.remote_field.on_delete is models.SET_NULL
