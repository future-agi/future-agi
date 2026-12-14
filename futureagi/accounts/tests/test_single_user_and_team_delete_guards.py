"""Regression tests for rank, cross-organization, and dependents guards on
single-user delete (POST /accounts/user/delete/) and owner team delete
(DELETE /accounts/team/users/<member_id>/).
"""

import uuid

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import OrganizationRoles, Workspace, WorkspaceMembership
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

DELETE_USER_URL = "/accounts/user/delete/"


def _org(prefix: str) -> Organization:
    return Organization.objects.create(name=f"{prefix}-{uuid.uuid4().hex[:8]}")


def _account(
    org: Organization,
    email_prefix: str,
    legacy_role: str,
    level: int,
    *,
    invited_by: User | None = None,
) -> User:
    user = User.objects.create(
        email=f"{email_prefix}-{uuid.uuid4().hex[:8]}@example.com",
        name=email_prefix,
        organization=org,
        organization_role=legacy_role,
        is_active=True,
        invited_by=invited_by,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=legacy_role,
        level=level,
        is_active=True,
        invited_by=invited_by,
    )
    return user


def _make_dependent(kind: str, org: Organization, target: User) -> None:
    if kind == "invited_user":
        _account(
            org, "invitee", OrganizationRoles.MEMBER, Level.MEMBER, invited_by=target
        )
    elif kind == "invited_org_membership":
        other = User.objects.create(
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            name="other",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            user=other,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
            invited_by=target,
        )
    elif kind == "created_workspace":
        Workspace.no_workspace_objects.create(
            name=f"ws-{uuid.uuid4().hex[:8]}",
            organization=org,
            created_by=target,
            is_active=True,
        )
    elif kind == "invited_workspace_membership":
        ws = Workspace.no_workspace_objects.create(
            name=f"ws-{uuid.uuid4().hex[:8]}",
            organization=org,
            is_active=True,
        )
        other = _account(org, "ws-member", OrganizationRoles.MEMBER, Level.MEMBER)
        WorkspaceMembership.no_workspace_objects.create(
            workspace=ws,
            user=other,
            role=OrganizationRoles.MEMBER,
            is_active=True,
            invited_by=target,
        )
    else:
        raise AssertionError(f"Unexpected dependent kind: {kind}")


class TestDeleteUserRankAndGuards:
    def test_admin_cannot_delete_another_admin(self):
        org = _org("rank-admin")
        _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        actor = _account(org, "admin-1", OrganizationRoles.ADMIN, Level.ADMIN)
        target = _account(org, "admin-2", OrganizationRoles.ADMIN, Level.ADMIN)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert User.objects.filter(pk=target.pk).exists()

    def test_admin_cannot_delete_non_last_owner(self):
        org = _org("rank-owner")
        _account(org, "owner-1", OrganizationRoles.OWNER, Level.OWNER)
        target_owner = _account(org, "owner-2", OrganizationRoles.OWNER, Level.OWNER)
        actor = _account(org, "admin", OrganizationRoles.ADMIN, Level.ADMIN)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target_owner.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert User.objects.filter(pk=target_owner.pk).exists()

    def test_admin_can_delete_member(self):
        org = _org("rank-member")
        _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        actor = _account(org, "admin", OrganizationRoles.ADMIN, Level.ADMIN)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not User.objects.filter(pk=target.pk).exists()

    def test_owner_can_delete_admin(self):
        org = _org("owner-del-admin")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "admin", OrganizationRoles.ADMIN, Level.ADMIN)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not User.objects.filter(pk=target.pk).exists()

    def test_delete_user_refused_when_member_of_another_organization(self):
        org_a = _org("org-a")
        org_b = _org("org-b")
        actor = _account(org_a, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org_a, "shared", OrganizationRoles.MEMBER, Level.MEMBER)
        OrganizationMembership.objects.create(
            user=target,
            organization=org_b,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert User.objects.filter(pk=target.pk).exists()
        assert OrganizationMembership.objects.filter(
            user=target, organization=org_b, is_active=True
        ).exists()

    @pytest.mark.parametrize(
        "kind",
        [
            "invited_user",
            "invited_org_membership",
            "created_workspace",
            "invited_workspace_membership",
        ],
    )
    def test_delete_user_refused_when_account_has_dependents(self, kind):
        org = _org("deps-single")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)
        _make_dependent(kind, org, target)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert User.objects.filter(pk=target.pk).exists()


class TestManageTeamDeleteGuards:
    def test_team_delete_refused_when_member_of_another_organization(self):
        org_a = _org("team-org-a")
        org_b = _org("team-org-b")
        actor = _account(org_a, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org_a, "shared", OrganizationRoles.MEMBER, Level.MEMBER)
        OrganizationMembership.objects.create(
            user=target,
            organization=org_b,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.delete(f"/accounts/team/users/{target.pk}/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert User.objects.filter(pk=target.pk).exists()
        assert OrganizationMembership.objects.filter(
            user=target, organization=org_b, is_active=True
        ).exists()

    @pytest.mark.parametrize(
        "kind",
        [
            "invited_user",
            "invited_org_membership",
            "created_workspace",
            "invited_workspace_membership",
        ],
    )
    def test_team_delete_refused_when_account_has_dependents(self, kind):
        org = _org("deps-team")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)
        _make_dependent(kind, org, target)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.delete(f"/accounts/team/users/{target.pk}/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert User.objects.filter(pk=target.pk).exists()

    def test_team_delete_succeeds_for_plain_member(self):
        org = _org("team-ok")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.delete(f"/accounts/team/users/{target.pk}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not User.objects.filter(pk=target.pk).exists()
