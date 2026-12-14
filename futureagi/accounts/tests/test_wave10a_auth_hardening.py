"""Tests for Wave-10A session revocation, member removal, and sign-in signals."""

import hashlib
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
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
            role=OrganizationRoles.MEMBER,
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
