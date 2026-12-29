"""Regression tests for rank, cross-organization, and linked-row guards on
single-user delete (POST /accounts/user/delete/) and owner team delete
(DELETE /accounts/team/users/<member_id>/).
"""

import uuid
from unittest.mock import call, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import OrganizationRoles, Workspace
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

    def test_delete_user_clears_linked_inviter_and_workspace_creator(self):
        org = _org("linked-single")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)
        invitee = _account(
            org, "invitee", OrganizationRoles.MEMBER, Level.MEMBER, invited_by=target
        )
        ws = Workspace.no_workspace_objects.create(
            name=f"ws-{uuid.uuid4().hex[:8]}",
            organization=org,
            created_by=target,
            is_active=True,
        )

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.post(
            DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not User.objects.filter(pk=target.pk).exists()
        invitee.refresh_from_db()
        assert invitee.invited_by_id is None
        ws.refresh_from_db()
        assert ws.created_by_id is None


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

    def test_team_delete_clears_linked_inviter_and_workspace_creator(self):
        org = _org("linked-team")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)
        invitee = _account(
            org, "invitee", OrganizationRoles.MEMBER, Level.MEMBER, invited_by=target
        )
        ws = Workspace.no_workspace_objects.create(
            name=f"ws-{uuid.uuid4().hex[:8]}",
            organization=org,
            created_by=target,
            is_active=True,
        )

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.delete(f"/accounts/team/users/{target.pk}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not User.objects.filter(pk=target.pk).exists()
        invitee.refresh_from_db()
        assert invitee.invited_by_id is None
        ws.refresh_from_db()
        assert ws.created_by_id is None

    def test_team_delete_succeeds_for_plain_member(self):
        org = _org("team-ok")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)

        client = APIClient()
        client.force_authenticate(user=actor)
        response = client.delete(f"/accounts/team/users/{target.pk}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not User.objects.filter(pk=target.pk).exists()


def _keys_for(org: Organization, target: User) -> tuple[OrgApiKey, ...]:
    direct = OrgApiKey.objects.create(organization=org, type="user", user=target)
    minted = OrgApiKey.objects.create(
        organization=org, type="rl_trainer", minted_by=target
    )
    retained = OrgApiKey.objects.create(organization=org, type="system")
    return direct, minted, retained


def _assert_revoked_on_commit(publish, direct, minted, retained) -> None:
    assert publish.call_count == 2
    publish.assert_has_calls(
        [call(key.api_key, key.secret_key) for key in (direct, minted)],
        any_order=True,
    )
    assert not OrgApiKey.objects.filter(pk__in=(direct.pk, minted.pk)).exists()
    assert OrgApiKey.objects.filter(pk=retained.pk).exists()


class TestDeleteRevokesKeysOnCommit:
    def test_delete_user_revokes_held_and_minted_keys_on_commit(
        self, django_capture_on_commit_callbacks
    ):
        org = _org("keys-single")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)
        direct, minted, retained = _keys_for(org, target)

        client = APIClient()
        client.force_authenticate(user=actor)
        with (
            patch("accounts.views.workspace_management.clear_user_redis_cache"),
            patch("accounts.key_cache.publish_key_revocation") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post(
                DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
            )
            publish.assert_not_called()

        assert response.status_code == status.HTTP_200_OK, response.content
        _assert_revoked_on_commit(publish, direct, minted, retained)

    def test_team_delete_revokes_held_and_minted_keys_on_commit(
        self, django_capture_on_commit_callbacks
    ):
        org = _org("keys-team")
        actor = _account(org, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org, "member", OrganizationRoles.MEMBER, Level.MEMBER)
        direct, minted, retained = _keys_for(org, target)

        client = APIClient()
        client.force_authenticate(user=actor)
        with (
            patch("accounts.views.workspace_management.clear_user_redis_cache"),
            patch("accounts.key_cache.publish_key_revocation") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.delete(f"/accounts/team/users/{target.pk}/")
            publish.assert_not_called()

        assert response.status_code == status.HTTP_200_OK, response.content
        _assert_revoked_on_commit(publish, direct, minted, retained)

    def test_refused_delete_keeps_keys_and_publishes_nothing(
        self, django_capture_on_commit_callbacks
    ):
        org_a = _org("keys-refused-a")
        org_b = _org("keys-refused-b")
        actor = _account(org_a, "owner", OrganizationRoles.OWNER, Level.OWNER)
        target = _account(org_a, "shared", OrganizationRoles.MEMBER, Level.MEMBER)
        OrganizationMembership.objects.create(
            user=target,
            organization=org_b,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        direct, minted, retained = _keys_for(org_a, target)

        client = APIClient()
        client.force_authenticate(user=actor)
        with (
            patch("accounts.views.workspace_management.clear_user_redis_cache"),
            patch("accounts.key_cache.publish_key_revocation") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post(
                DELETE_USER_URL, {"user_id": str(target.pk)}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        publish.assert_not_called()
        assert (
            OrgApiKey.objects.filter(pk__in=(direct.pk, minted.pk, retained.pk)).count()
            == 3
        )
