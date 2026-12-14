"""Tests for Wave-10A session revocation, member removal, and sign-in signals."""

import hashlib
from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import (
    OrganizationMembership,
    OrganizationRoles,
)
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ai_tools.base import ToolContext
from ai_tools.tools.users.remove_user import RemoveUserInput, RemoveUserTool
from tfc.constants.levels import Level


def _make_org_and_users():
    org = Organization.objects.create(name="Wave10A Org")
    ws1 = Workspace.objects.create(name="WS One", organization=org)
    ws2 = Workspace.objects.create(name="WS Two", organization=org)

    owner = User.objects.create_user(
        email="owner@wave10a.test",
        password="TestPassword123!",
        name="Owner",
        organization=org,
        role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=ws1,
        role="admin",
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )

    member = User.objects.create_user(
        email="member@wave10a.test",
        password="TestPassword123!",
        name="Member",
        organization=org,
        role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member, workspace=ws1, role="member", level=Level.MEMBER, is_active=True
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member, workspace=ws2, role="member", level=Level.MEMBER, is_active=True
    )
    return org, ws1, ws2, owner, member


@pytest.mark.django_db
class TestFailClosedSessionRevocation:
    def test_member_remove_fails_closed_when_cache_unavailable(self):
        org, _, _, owner, member = _make_org_and_users()
        token = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        client = APIClient()
        client.force_authenticate(user=owner)

        with patch.object(cache, "delete", side_effect=ConnectionError("redis down")):
            response = client.delete(
                "/accounts/organization/members/remove/",
                {"user_id": str(member.id)},
                format="json",
                HTTP_X_ORGANIZATION_ID=str(org.id),
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        # Membership and DB token must roll back cleanly.
        membership = OrganizationMembership.objects.get(user=member, organization=org)
        assert membership.is_active is True
        token.refresh_from_db()
        assert token.is_active is True

    def test_ai_tool_remove_user_fails_closed_when_cache_unavailable(self):
        org, ws1, _, owner, member = _make_org_and_users()
        token = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        client = ToolContext(
            user=owner, organization=org, workspace=ws1, support_session=False
        )

        with patch.object(cache, "delete", side_effect=ConnectionError("redis down")):
            result = RemoveUserTool().execute(
                RemoveUserInput(user_id=member.id), client
            )

        assert result.is_error
        assert result.error_code == "SERVICE_UNAVAILABLE"
        membership = OrganizationMembership.objects.get(user=member, organization=org)
        assert membership.is_active is True
        token.refresh_from_db()
        assert token.is_active is True

    def test_manage_team_delete_primary_and_invited_atomic_session_revocation(self):
        org, ws1, _, owner, member = _make_org_and_users()
        primary_token = AuthToken.objects.create(
            user=member,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        client = APIClient()
        client.force_authenticate(user=owner)

        # Primary member full removal rolls back seats, tokens, and user on cache outage
        with patch.object(cache, "delete", side_effect=ConnectionError("redis down")):
            resp = client.delete(
                f"/accounts/team/users/{member.id}/",
                HTTP_X_ORGANIZATION_ID=str(org.id),
            )
        assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert User.objects.filter(id=member.id).exists()
        primary_token.refresh_from_db()
        assert primary_token.is_active is True
        assert WorkspaceMembership.no_workspace_objects.filter(
            user=member, workspace=ws1, is_active=True
        ).exists()

        # Invited member full removal revokes sessions and rolls back on cache outage
        other_org = Organization.objects.create(name="Home Org")
        invited_user = User.objects.create_user(
            email="invited@wave10a.test",
            password="TestPassword123!",
            name="Invited",
            organization=other_org,
            organization_role=OrganizationRoles.MEMBER,
        )
        OrganizationMembership.objects.create(
            user=invited_user,
            organization=org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=invited_user,
            workspace=ws1,
            role="member",
            level=Level.MEMBER,
            is_active=True,
        )
        invited_token = AuthToken.objects.create(
            user=invited_user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
        )
        cache.set(f"access_token_{invited_token.id}", "cached-session", 3600)

        with patch.object(cache, "delete", side_effect=ConnectionError("redis down")):
            resp_fail = client.delete(
                f"/accounts/team/users/{invited_user.id}/",
                HTTP_X_ORGANIZATION_ID=str(org.id),
            )
        assert resp_fail.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert OrganizationMembership.objects.filter(
            user=invited_user, organization=org, is_active=True
        ).exists()
        invited_token.refresh_from_db()
        assert invited_token.is_active is True

        resp_ok = client.delete(
            f"/accounts/team/users/{invited_user.id}/",
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
        assert resp_ok.status_code == status.HTTP_200_OK
        invited_token.refresh_from_db()
        assert invited_token.is_active is False
        assert cache.get(f"access_token_{invited_token.id}") is None


@pytest.mark.django_db
class TestWorkspaceRemovalAndLegacyMembers:
    def test_workspace_only_removal_disables_workspace_bound_key(self):
        org, ws1, _, owner, member = _make_org_and_users()
        key = OrgApiKey.no_workspace_objects.create(
            organization=org,
            workspace=ws1,
            user=member,
            type="user",
            enabled=True,
        )
        client = APIClient()
        client.force_authenticate(user=owner)

        response = client.delete(
            f"/accounts/workspace/{ws1.id}/members/remove/",
            {"user_id": str(member.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
        assert response.status_code == status.HTTP_200_OK

        key.refresh_from_db()
        assert key.enabled is False
        # Even if re-enabled, APIKeyAuthentication refuses access to removed workspace.
        key.enabled = True
        key.save(update_fields=["enabled"])
        factory_req = (
            APIClient()
            .get(
                "/opentelemetry.proto.collector.trace.v1.TraceService/Export",
                HTTP_X_API_KEY=key.api_key,
                HTTP_X_SECRET_KEY=key.secret_key,
            )
            .wsgi_request
        )
        with pytest.raises(PermissionDenied):
            APIKeyAuthentication().authenticate(factory_req)

    def test_legacy_fk_only_member_can_be_removed_via_member_remove_and_ai_tool(self):
        org, ws1, _, owner, _ = _make_org_and_users()
        legacy_user = User.objects.create_user(
            email="legacy@wave10a.test",
            password="TestPassword123!",
            name="Legacy",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=legacy_user,
            workspace=ws1,
            role="member",
            level=Level.MEMBER,
            is_active=True,
        )
        assert not OrganizationMembership.objects.filter(
            user=legacy_user, organization=org
        ).exists()

        client = APIClient()
        client.force_authenticate(user=owner)
        response = client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(legacy_user.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
        assert response.status_code == status.HTTP_200_OK
        legacy_user.refresh_from_db()
        assert legacy_user.organization_id is None
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user=legacy_user, is_active=True
        ).exists()

        # Re-attach legacy FK and test ai_tools RemoveUserTool
        legacy_user.organization = org
        legacy_user.save(update_fields=["organization"])
        ctx = ToolContext(
            user=owner, organization=org, workspace=ws1, support_session=False
        )
        result = RemoveUserTool().execute(RemoveUserInput(user_id=legacy_user.id), ctx)
        assert not result.is_error
        legacy_user.refresh_from_db()
        assert legacy_user.organization_id is None

    def test_admin_cannot_remove_legacy_fk_only_owner_or_peer_admin(self):
        org, ws1, _, owner, _ = _make_org_and_users()
        actor_admin = User.objects.create_user(
            email="actor-admin@wave10a.test",
            password="TestPassword123!",
            name="Actor Admin",
            organization=org,
            organization_role=OrganizationRoles.ADMIN,
        )
        OrganizationMembership.objects.create(
            user=actor_admin,
            organization=org,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=actor_admin,
            workspace=ws1,
            role="admin",
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
        )

        legacy_owner = User.objects.create_user(
            email="legacy-owner@wave10a.test",
            password="TestPassword123!",
            name="Legacy Owner",
            organization=org,
            organization_role=OrganizationRoles.OWNER,
        )
        legacy_admin = User.objects.create_user(
            email="legacy-admin@wave10a.test",
            password="TestPassword123!",
            name="Legacy Admin",
            organization=org,
            organization_role=OrganizationRoles.ADMIN,
        )

        admin_client = APIClient()
        admin_client.force_authenticate(user=actor_admin)

        # Admin cannot remove legacy Owner even though a second Owner exists
        resp_owner = admin_client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(legacy_owner.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
        assert resp_owner.status_code == status.HTTP_403_FORBIDDEN
        legacy_owner.refresh_from_db()
        assert legacy_owner.organization_id == org.id

        # Admin cannot remove peer legacy Admin
        resp_admin = admin_client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(legacy_admin.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
        assert resp_admin.status_code == status.HTTP_403_FORBIDDEN
        legacy_admin.refresh_from_db()
        assert legacy_admin.organization_id == org.id

        # Owner can remove legacy Admin
        owner_client = APIClient()
        owner_client.force_authenticate(user=owner)
        resp_ok = owner_client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(legacy_admin.id)},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(org.id),
        )
        assert resp_ok.status_code == status.HTTP_200_OK
        legacy_admin.refresh_from_db()
        assert legacy_admin.organization_id is None


@pytest.mark.django_db
class TestSourceFailureLoginSignal:
    def test_verified_password_after_source_failures_logs_hashed_account_ref(self):
        org, _, _, _, member = _make_org_and_users()
        client = APIClient()

        # Two wrong passwords from same IP for different accounts
        for target_email in ("missing1@wave10a.test", "missing2@wave10a.test"):
            resp = client.post(
                "/accounts/token/",
                {"email": target_email, "password": "WrongPassword123!"},
                format="json",
                REMOTE_ADDR="198.51.100.42",
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST

        with patch("accounts.views.user.logger") as mock_logger:
            resp = client.post(
                "/accounts/token/",
                {"email": member.email, "password": "TestPassword123!"},
                format="json",
                REMOTE_ADDR="198.51.100.42",
            )

        assert resp.status_code == status.HTTP_200_OK
        expected_ref = hashlib.sha256(str(member.id).encode()).hexdigest()[:16]
        matched = [
            call
            for call in mock_logger.info.call_args_list
            if call.args and call.args[0] == "signin_verified_after_source_failures"
        ]
        assert len(matched) == 1
        kwargs = matched[0].kwargs
        assert kwargs["account_ref"] == expected_ref
        assert kwargs["prior_failures"] >= 2
        assert "email" not in kwargs
