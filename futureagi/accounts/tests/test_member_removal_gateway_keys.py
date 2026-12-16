"""Tests that member removal reports org-shared gateway keys created by the member."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccAPIKey
from tfc.constants.levels import Level


@pytest.fixture(autouse=True)
def _owner_membership(user, organization):
    OrganizationMembership.objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": "Owner",
            "level": Level.OWNER,
            "is_active": True,
        },
    )


@pytest.fixture
def member_user(db, organization):
    member = User.objects.create_user(
        email="gateway-creator@futureagi.com",
        password="memberpass123",
        name="Gateway Creator",
        organization=organization,
        organization_role="Member",
    )
    org_mem = OrganizationMembership.objects.create(
        user=member,
        organization=organization,
        role="Member",
        level=Level.MEMBER,
        is_active=True,
    )
    workspace = Workspace.objects.get(organization=organization, is_default=True)
    WorkspaceMembership.objects.create(
        workspace=workspace,
        user=member,
        role="Workspace Viewer",
        level=Level.WORKSPACE_VIEWER,
        is_active=True,
        organization_membership=org_mem,
    )
    return member


def _create_gateway_key(
    *,
    organization,
    creator,
    name: str,
    gateway_key_id: str,
    status_value: str = AgentccAPIKey.ACTIVE,
    deleted: bool = False,
    expires_at=None,
    key_prefix: str = "gw_live_pref",
    key_hash: str = "deadbeefcafebabe0123456789abcdef0123456789abcdef0123456789abcdef",
):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        user=creator,
        name=name,
        gateway_key_id=gateway_key_id,
        key_prefix=key_prefix,
        key_hash=key_hash,
        status=status_value,
        deleted=deleted,
        expires_at=expires_at,
    )


@pytest.mark.integration
@pytest.mark.api
class TestMemberRemovalGatewayKeys:
    def test_member_remove_returns_active_created_gateway_keys_without_secrets(
        self, auth_client, member_user, organization, user
    ):
        future_expiry = timezone.now() + timedelta(days=7)
        past_expiry = timezone.now() - timedelta(minutes=5)

        active_key_b = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Zeta Gateway Key",
            gateway_key_id="gw-active-zeta",
            key_prefix="gw_zeta_pref",
            key_hash="1111111111111111111111111111111111111111111111111111111111111111",
        )
        active_key_a = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Alpha Gateway Key",
            gateway_key_id="gw-active-alpha",
            expires_at=future_expiry,
            key_prefix="gw_alpha_pref",
            key_hash="2222222222222222222222222222222222222222222222222222222222222222",
        )
        # Keys that must NOT appear in the response:
        _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Revoked Key",
            gateway_key_id="gw-revoked",
            status_value=AgentccAPIKey.REVOKED,
        )
        _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Expired Status Key",
            gateway_key_id="gw-expired-status",
            status_value=AgentccAPIKey.EXPIRED,
        )
        _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Past Expiry Key",
            gateway_key_id="gw-past-expiry",
            expires_at=past_expiry,
        )
        _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Deleted Key",
            gateway_key_id="gw-deleted",
            deleted=True,
        )
        _create_gateway_key(
            organization=organization,
            creator=user,
            name="Owner Created Key",
            gateway_key_id="gw-owner-key",
        )
        other_org = Organization.objects.create(name="Other Gateway Org")
        _create_gateway_key(
            organization=other_org,
            creator=member_user,
            name="Other Org Key",
            gateway_key_id="gw-other-org",
        )

        resp = auth_client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        result = resp.json()["result"]
        assert result["created_gateway_keys"] == [
            {"id": str(active_key_a.id), "name": "Alpha Gateway Key"},
            {"id": str(active_key_b.id), "name": "Zeta Gateway Key"},
        ]

        for entry in result["created_gateway_keys"]:
            assert set(entry.keys()) == {"id", "name"}

        raw_body = json.dumps(resp.json())
        for secret_material in (
            "gw_zeta_pref",
            "gw_alpha_pref",
            "gw-active-zeta",
            "gw-active-alpha",
            "1111111111111111111111111111111111111111111111111111111111111111",
            "2222222222222222222222222222222222222222222222222222222222222222",
        ):
            assert secret_material not in raw_body

        # Org-shared gateway keys remain active so org traffic is not interrupted.
        active_key_a.refresh_from_db()
        active_key_b.refresh_from_db()
        assert active_key_a.status == AgentccAPIKey.ACTIVE
        assert active_key_b.status == AgentccAPIKey.ACTIVE

    def test_member_remove_without_gateway_keys_returns_empty_list(
        self, auth_client, member_user
    ):
        resp = auth_client.delete(
            "/accounts/organization/members/remove/",
            {"user_id": str(member_user.id)},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert resp.json()["result"]["created_gateway_keys"] == []

    def test_delete_users_reports_created_gateway_keys_before_user_deletion(
        self, auth_client, member_user, organization
    ):
        active_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Shared Production Key",
            gateway_key_id="gw-shared-prod",
            key_prefix="gw_prod_pref",
            key_hash="3333333333333333333333333333333333333333333333333333333333333333",
        )

        resp = auth_client.delete(
            "/accounts/delete-users/",
            {"user_ids": [str(member_user.id)]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        body = resp.json()
        assert body == [
            {
                "user_id": str(member_user.id),
                "message": "User deleted successfully.",
                "created_gateway_keys": [
                    {"id": str(active_key.id), "name": "Shared Production Key"}
                ],
            }
        ]

        raw_body = json.dumps(body)
        assert "gw_prod_pref" not in raw_body
        assert "gw-shared-prod" not in raw_body
        assert (
            "3333333333333333333333333333333333333333333333333333333333333333"
            not in raw_body
        )

        active_key.refresh_from_db()
        assert active_key.status == AgentccAPIKey.ACTIVE
        assert active_key.user_id is None
