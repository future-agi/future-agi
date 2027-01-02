"""Tests for resolve_org_role key fallback and removed/cancelled member exclusion."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from accounts.views.keys import SecretKeyAPIViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def _make_org_and_owner(suffix: str):
    org = Organization.objects.create(name=f"Role Fallback Org {suffix}")
    owner = User.objects.create_user(
        email=f"owner-{suffix}@example.com",
        password="test-password-123!",
        name="Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name=f"Role Fallback WS {suffix}",
        organization=org,
        is_default=True,
        created_by=owner,
    )
    return org, owner, ws


def test_delete_secret_key_uses_resolve_org_role_and_refuses_removed_owner():
    org, owner, _ = _make_org_and_owner("del-key")
    removed = User.objects.create_user(
        email="removed-key-owner@example.com",
        password="test-password-123!",
        name="Removed Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=removed,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=False,
        deleted=True,
    )
    org_key = OrgApiKey.objects.create(
        organization=org,
        name="Key To Protect",
        api_key="test-api-key-val",
        secret_key="test-secret-key-val",
    )

    factory = APIRequestFactory()
    request = factory.delete(
        "/accounts/key/delete_secret_key/",
        {"key_id": str(org_key.id)},
        format="json",
    )
    force_authenticate(request, user=removed)
    request.organization = org
    response = SecretKeyAPIViewSet.as_view({"delete": "delete_secret_key"})(request)

    assert response.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_403_FORBIDDEN,
    )
    org_key.refresh_from_db()
    assert org_key.deleted is False


def test_get_current_organization_returns_none_for_removed_member():
    org, _, _ = _make_org_and_owner("curr-org")
    removed = User.objects.create_user(
        email="removed-curr-org@example.com",
        password="test-password-123!",
        name="Removed Member",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    OrganizationMembership.all_objects.create(
        user=removed,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=False,
        deleted=True,
    )

    client = APIClient()
    client.force_authenticate(user=removed)
    response = client.get("/accounts/organizations/current/")

    assert response.status_code == status.HTTP_200_OK
    result = response.json().get("result", {})
    assert result.get("organization") is None


def test_inactive_team_list_excludes_removed_and_cancelled_accounts_but_keeps_pending():
    org, owner, _ = _make_org_and_owner("inactive-list")

    removed_user = User.objects.create_user(
        email="removed-inactive@example.com",
        password="test-password-123!",
        name="Removed Inactive",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
    )
    OrganizationMembership.all_objects.create(
        user=removed_user,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
    )

    cancelled_invitee = User.objects.create_user(
        email="cancelled-invitee@example.com",
        password="test-password-123!",
        name="Cancelled Invitee",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
        invited_by=owner,
    )
    OrganizationMembership.all_objects.create(
        user=cancelled_invitee,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    OrganizationInvite.no_workspace_objects.create(
        organization=org,
        target_email=cancelled_invitee.email,
        invited_by=owner,
        level=Level.MEMBER,
        status=InviteStatus.CANCELLED,
    )

    pending_invitee = User.objects.create_user(
        email="pending-invitee@example.com",
        password="test-password-123!",
        name="Pending Invitee",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
        is_active=False,
        invited_by=owner,
    )
    OrganizationMembership.all_objects.create(
        user=pending_invitee,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    OrganizationInvite.no_workspace_objects.create(
        organization=org,
        target_email=pending_invitee.email,
        invited_by=owner,
        level=Level.MEMBER,
        status=InviteStatus.PENDING,
    )

    client = APIClient()
    client.force_authenticate(user=owner)
    response = client.get("/accounts/team/users/", {"is_active": "false"})

    assert response.status_code == status.HTTP_200_OK
    ids = {row["id"] for row in response.json()["result"]["results"]}
    assert str(removed_user.id) not in ids
    assert str(cancelled_invitee.id) not in ids
    assert str(pending_invitee.id) in ids
