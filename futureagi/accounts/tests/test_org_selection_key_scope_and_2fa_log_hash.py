"""Regression tests for organization-selection API-key scope enforcement
and hashed user-id logging on the 2FA setup failure path.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import OrganizationRoles, Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from accounts.services.two_factor_challenge import hashed_user_id
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

SELECT_ORG_URL = "/accounts/organizations/"
SWITCH_ORG_URL = "/accounts/organizations/switch/"
CURRENT_ORG_URL = "/accounts/organizations/current/"
TOTP_SETUP_URL = "/accounts/2fa/totp/setup/"


def _make_org_with_workspace(prefix: str) -> tuple[Organization, Workspace]:
    org = Organization.objects.create(name=f"{prefix}-{uuid.uuid4().hex[:8]}")
    ws = Workspace.no_workspace_objects.create(
        name=f"{prefix}-ws-{uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=True,
        is_active=True,
    )
    return org, ws


def _make_multi_org_user() -> tuple[
    User, Organization, Workspace, Organization, Workspace, OrgApiKey
]:
    org_a, ws_a = _make_org_with_workspace("org-a")
    org_b, ws_b = _make_org_with_workspace("org-b")
    user = User.objects.create_user(
        email=f"multi-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="Multi Org User",
        organization=org_a,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    mem_a = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    mem_b = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_b,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws_a,
        organization_membership=mem_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws_b,
        organization_membership=mem_b,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    user.update_config(
        currentOrganizationId=str(org_a.id),
        selected_organization_id=str(org_a.id),
        currentWorkspaceId=str(ws_a.id),
    )
    key = OrgApiKey.objects.create(
        organization=org_a,
        user=user,
        name="org-a-key",
    )
    return user, org_a, ws_a, org_b, ws_b, key


def _api_key_client(key: OrgApiKey) -> APIClient:
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )
    return client


class TestOrgSelectionApiKeyScope:
    def test_api_key_cannot_select_another_organization(self):
        user, org_a, _, org_b, _, key = _make_multi_org_user()
        client = _api_key_client(key)

        response = client.post(
            SELECT_ORG_URL, {"organization_id": str(org_b.id)}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        user.refresh_from_db()
        assert user.config["currentOrganizationId"] == str(org_a.id)
        assert user.config["selected_organization_id"] == str(org_a.id)

    def test_api_key_cannot_select_its_own_organization(self):
        user, org_a, _, _, _, key = _make_multi_org_user()
        client = _api_key_client(key)

        response = client.post(
            SELECT_ORG_URL, {"organization_id": str(org_a.id)}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        user.refresh_from_db()
        assert user.config["currentOrganizationId"] == str(org_a.id)

    def test_api_key_cannot_switch_to_another_organization(self):
        user, org_a, ws_a, org_b, _, key = _make_multi_org_user()
        client = _api_key_client(key)

        response = client.post(
            SWITCH_ORG_URL, {"organization_id": str(org_b.id)}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert org_b.name not in response.content.decode("utf-8", errors="ignore")
        user.refresh_from_db()
        assert user.config["currentOrganizationId"] == str(org_a.id)
        assert user.config["selected_organization_id"] == str(org_a.id)
        assert user.config["currentWorkspaceId"] == str(ws_a.id)

    def test_api_key_cannot_switch_to_its_own_organization(self):
        user, org_a, _, _, _, key = _make_multi_org_user()
        client = _api_key_client(key)

        response = client.post(
            SWITCH_ORG_URL, {"organization_id": str(org_a.id)}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    def test_api_key_current_organization_always_returns_bound_org(self):
        user, org_a, _, org_b, _, key = _make_multi_org_user()
        user.update_config(
            currentOrganizationId=str(org_b.id),
            selected_organization_id=str(org_b.id),
        )
        client = _api_key_client(key)

        response = client.get(CURRENT_ORG_URL)

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json().get("result", response.json())
        assert body["organization"]["id"] == str(org_a.id)

    def test_session_user_can_still_select_and_switch_organization(self):
        user, _, _, org_b, ws_b, _ = _make_multi_org_user()
        client = APIClient()
        tokens = issue_tokens(user)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        sel = client.post(
            SELECT_ORG_URL, {"organization_id": str(org_b.id)}, format="json"
        )
        assert sel.status_code == status.HTTP_200_OK, sel.content

        sw = client.post(
            SWITCH_ORG_URL, {"organization_id": str(org_b.id)}, format="json"
        )
        assert sw.status_code == status.HTTP_200_OK, sw.content
        user.refresh_from_db()
        assert user.config["currentOrganizationId"] == str(org_b.id)
        assert user.config["currentWorkspaceId"] == str(ws_b.id)


class TestTotpSetupFailureLogsHashedUserId:
    def test_unexpected_totp_setup_error_logs_hashed_user_id_only(self):
        user, _, _, _, _, _ = _make_multi_org_user()
        client = APIClient()
        tokens = issue_tokens(user)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        with (
            patch(
                "accounts.views.two_factor_views.create_totp_device",
                side_effect=ValueError("unexpected internal detail"),
            ),
            patch("accounts.views.two_factor_views.logger") as mock_logger,
        ):
            response = client.post(TOTP_SETUP_URL)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        mock_logger.warning.assert_called_once()
        event_name = mock_logger.warning.call_args.args[0]
        kwargs = mock_logger.warning.call_args.kwargs
        assert event_name == "totp_setup_failed"
        assert kwargs.get("user_id_hash") == hashed_user_id(user.id)
        assert "user_id" not in kwargs
        assert str(user.id) not in str(kwargs)
