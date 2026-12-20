"""Tests that member removal revokes gateway API keys and grants while reporting
non-secret metadata and leaving other members' and other organizations' keys untouched."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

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
        self,
        auth_client,
        member_user,
        organization,
        user,
        django_capture_on_commit_callbacks,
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
        # Keys that must NOT appear in created_gateway_keys response:
        already_revoked = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Revoked Key",
            gateway_key_id="gw-revoked",
            status_value=AgentccAPIKey.REVOKED,
        )
        expired_status = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Expired Status Key",
            gateway_key_id="gw-expired-status",
            status_value=AgentccAPIKey.EXPIRED,
        )
        past_expiry_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Past Expiry Key",
            gateway_key_id="gw-past-expiry",
            expires_at=past_expiry,
        )
        deleted_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Deleted Key",
            gateway_key_id="gw-deleted",
            deleted=True,
        )
        owner_key = _create_gateway_key(
            organization=organization,
            creator=user,
            name="Owner Created Key",
            gateway_key_id="gw-owner-key",
        )
        other_org = Organization.objects.create(name="Other Gateway Org")
        other_org_key = _create_gateway_key(
            organization=other_org,
            creator=member_user,
            name="Other Org Key",
            gateway_key_id="gw-other-org",
        )

        with (
            patch(
                "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
                return_value=True,
            ) as mock_gw_revoke,
            patch(
                "mcp_server.oauth_revocation.revoke_mcp_oauth_grants"
            ) as mock_grant_revoke,
            django_capture_on_commit_callbacks(execute=True),
        ):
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

        # Removed member's active keys in this org are revoked in DB and on gateway.
        for key in (active_key_a, active_key_b, past_expiry_key, deleted_key):
            key.refresh_from_db()
            assert key.status == AgentccAPIKey.REVOKED

        # Already-revoked / expired keys remain unchanged; not re-sent to gateway.
        already_revoked.refresh_from_db()
        expired_status.refresh_from_db()
        assert already_revoked.status == AgentccAPIKey.REVOKED
        assert expired_status.status == AgentccAPIKey.EXPIRED

        # Other member's key in this org and removed member's key in another org stay ACTIVE.
        owner_key.refresh_from_db()
        other_org_key.refresh_from_db()
        assert owner_key.status == AgentccAPIKey.ACTIVE
        assert other_org_key.status == AgentccAPIKey.ACTIVE

        revoked_gw_ids = {call.args[0] for call in mock_gw_revoke.call_args_list}
        assert revoked_gw_ids == {
            "gw-active-alpha",
            "gw-active-zeta",
            "gw-past-expiry",
            "gw-deleted",
        }
        assert "gw-owner-key" not in revoked_gw_ids
        assert "gw-other-org" not in revoked_gw_ids
        assert "gw-revoked" not in revoked_gw_ids

        # MCP OAuth grants for this member in this organization were revoked.
        assert any(
            call.kwargs.get("user_id") == member_user.id
            and call.kwargs.get("organization_id") == organization.id
            for call in mock_grant_revoke.call_args_list
        )

    def test_member_remove_without_gateway_keys_returns_empty_list(
        self, auth_client, member_user, django_capture_on_commit_callbacks
    ):
        with (
            patch(
                "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
                return_value=True,
            ) as mock_gw_revoke,
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = auth_client.delete(
                "/accounts/organization/members/remove/",
                {"user_id": str(member_user.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        assert resp.json()["result"]["created_gateway_keys"] == []
        mock_gw_revoke.assert_not_called()

    def test_member_remove_gateway_key_revocation_is_idempotent(
        self, auth_client, member_user, organization, django_capture_on_commit_callbacks
    ):
        active_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Idempotent Key",
            gateway_key_id="gw-idempotent-1",
        )

        with patch(
            "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
            return_value=True,
        ) as mock_gw_revoke:
            with django_capture_on_commit_callbacks(execute=True):
                first = auth_client.delete(
                    "/accounts/organization/members/remove/",
                    {"user_id": str(member_user.id)},
                    format="json",
                )
            assert first.status_code == status.HTTP_200_OK, first.json()
            assert mock_gw_revoke.call_count == 1

            mock_gw_revoke.reset_mock()
            with django_capture_on_commit_callbacks(execute=True):
                second = auth_client.delete(
                    "/accounts/organization/members/remove/",
                    {"user_id": str(member_user.id)},
                    format="json",
                )
            assert second.status_code == status.HTTP_200_OK, second.json()
            assert second.json()["result"]["created_gateway_keys"] == []
            mock_gw_revoke.assert_not_called()

        active_key.refresh_from_db()
        assert active_key.status == AgentccAPIKey.REVOKED

    def test_member_remove_marks_keys_revoked_even_when_gateway_unreachable(
        self, auth_client, member_user, organization, django_capture_on_commit_callbacks
    ):
        active_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Offline Gateway Key",
            gateway_key_id="gw-offline-1",
        )

        with (
            patch(
                "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
                return_value=False,
            ) as mock_gw_revoke,
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = auth_client.delete(
                "/accounts/organization/members/remove/",
                {"user_id": str(member_user.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        mock_gw_revoke.assert_called_once_with("gw-offline-1")
        active_key.refresh_from_db()
        assert active_key.status == AgentccAPIKey.REVOKED

    def test_delete_users_reports_created_gateway_keys_before_user_deletion(
        self,
        auth_client,
        member_user,
        organization,
        user,
        django_capture_on_commit_callbacks,
    ):
        active_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Shared Production Key",
            gateway_key_id="gw-shared-prod",
            key_prefix="gw_prod_pref",
            key_hash="3333333333333333333333333333333333333333333333333333333333333333",
        )
        owner_key = _create_gateway_key(
            organization=organization,
            creator=user,
            name="Owner Key Untouched",
            gateway_key_id="gw-owner-untouched",
        )

        with (
            patch(
                "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
                return_value=True,
            ) as mock_gw_revoke,
            django_capture_on_commit_callbacks(execute=True),
        ):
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
        owner_key.refresh_from_db()
        assert active_key.status == AgentccAPIKey.REVOKED
        assert active_key.user_id is None
        assert owner_key.status == AgentccAPIKey.ACTIVE
        mock_gw_revoke.assert_called_once_with("gw-shared-prod")

    def test_deactivate_user_revokes_gateway_keys_and_leaves_others_active(
        self,
        auth_client,
        member_user,
        organization,
        user,
        django_capture_on_commit_callbacks,
    ):
        member_key = _create_gateway_key(
            organization=organization,
            creator=member_user,
            name="Deactivated Member Key",
            gateway_key_id="gw-deact-member",
        )
        owner_key = _create_gateway_key(
            organization=organization,
            creator=user,
            name="Owner Stays Active",
            gateway_key_id="gw-deact-owner",
        )

        with (
            patch(
                "agentcc.services.auth_bridge.revoke_gateway_key_best_effort",
                return_value=True,
            ) as mock_gw_revoke,
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = auth_client.post(
                "/accounts/user/deactivate/",
                {"user_id": str(member_user.id)},
                format="json",
            )

        assert resp.status_code == status.HTTP_200_OK, resp.json()
        member_key.refresh_from_db()
        owner_key.refresh_from_db()
        assert member_key.status == AgentccAPIKey.REVOKED
        assert owner_key.status == AgentccAPIKey.ACTIVE
        mock_gw_revoke.assert_called_once_with("gw-deact-member")
