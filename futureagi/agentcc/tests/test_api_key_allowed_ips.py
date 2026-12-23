"""Regression tests for per-key allowed_ips and gateway key ownership/sync RBAC."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import gateway_key_payload
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_role_client(organization, workspace, org_role, level):
    suffix = uuid.uuid4().hex[:8]
    u = User.objects.create_user(
        email=f"apikey-{org_role.value.lower()}-{suffix}@example.com",
        password="testpassword123",
        name="API Key Tester",
        organization=organization,
        organization_role=org_role.value,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=u,
        organization=organization,
        defaults={"role": org_role.value, "level": level, "is_active": True},
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=u)
    client.set_workspace(workspace)
    return client, u


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestAPIKeyAllowedIPsAndOwnershipRBAC:
    def test_create_update_clear_and_sync_allowed_ips(self, auth_client):
        mock_client = MagicMock()
        mock_client.create_key.return_value = {
            "id": "key_ip_test_1",
            "key": "sk-agentcc-ip-test-secret-0001",
            "key_prefix": "sk-agentcc-ip",
            "models": [],
            "providers": [],
            "allowed_ips": ["203.0.113.0/24", "2001:db8::/32"],
        }
        mock_client.update_key.return_value = {"id": "key_ip_test_1"}

        with patch(
            "agentcc.services.auth_bridge.get_gateway_client",
            return_value=mock_client,
        ):
            # 1. Invalid IP/CIDR rejected on create
            bad_create = auth_client.post(
                "/agentcc/api-keys/",
                {"name": "bad-ip-key", "allowed_ips": ["not-an-ip"]},
                format="json",
            )
            assert bad_create.status_code == 400
            mock_client.create_key.assert_not_called()

            # 2. Valid IPv4 CIDR + IPv6 CIDR accepted, persisted, and synced on create
            want_ips = ["203.0.113.0/24", "2001:db8::/32"]
            resp = auth_client.post(
                "/agentcc/api-keys/",
                {"name": "good-ip-key", "allowed_ips": want_ips},
                format="json",
            )
            assert resp.status_code == 201, resp.json()
            result = resp.json()["result"]
            assert result["allowed_ips"] == want_ips
            assert "auth_allowed_ips" not in result.get("metadata", {})
            assert mock_client.create_key.call_args.kwargs["allowed_ips"] == want_ips

            key_id = result["id"]
            key_obj = AgentccAPIKey.no_workspace_objects.get(id=key_id)
            payload = gateway_key_payload(key_obj)
            assert payload["allowed_ips"] == want_ips
            assert "auth_allowed_ips" not in payload["metadata"]

            # 3. Invalid IP rejected on PATCH
            bad_patch = auth_client.patch(
                f"/agentcc/api-keys/{key_id}/",
                {"allowed_ips": ["999.0.0.1"]},
                format="json",
            )
            assert bad_patch.status_code == 400

            # 4. Valid PATCH updates allowed_ips and forwards to gateway without clobbering metadata
            new_ips = ["198.51.100.42"]
            ok_patch = auth_client.patch(
                f"/agentcc/api-keys/{key_id}/",
                {"allowed_ips": new_ips},
                format="json",
            )
            assert ok_patch.status_code == 200, ok_patch.json()
            assert ok_patch.json()["result"]["allowed_ips"] == new_ips
            assert mock_client.update_key.call_args.kwargs["allowed_ips"] == new_ips
            assert "metadata" not in mock_client.update_key.call_args.kwargs

            # 5. Updating metadata alone preserves stored allowed_ips
            meta_patch = auth_client.patch(
                f"/agentcc/api-keys/{key_id}/",
                {"metadata": {"env": "prod"}},
                format="json",
            )
            assert meta_patch.status_code == 200, meta_patch.json()
            assert meta_patch.json()["result"]["allowed_ips"] == new_ips
            assert "auth_allowed_ips" not in meta_patch.json()["result"]["metadata"]

            # 6. Clearing allowed_ips with [] clears stored list
            clear_patch = auth_client.patch(
                f"/agentcc/api-keys/{key_id}/",
                {"allowed_ips": []},
                format="json",
            )
            assert clear_patch.status_code == 200, clear_patch.json()
            assert clear_patch.json()["result"]["allowed_ips"] == []
            assert mock_client.update_key.call_args.kwargs["allowed_ips"] == []

    @patch("agentcc.views.api_key.auth_bridge")
    def test_member_cannot_sync_keys_but_admin_and_owner_can(
        self, mock_bridge, organization, workspace
    ):
        mock_bridge.sync_keys.return_value = 2

        member_client, _ = _make_role_client(
            organization, workspace, OrganizationRoles.MEMBER, Level.MEMBER
        )
        member_resp = member_client.post("/agentcc/api-keys/sync/")
        assert member_resp.status_code == 403
        mock_bridge.sync_keys.assert_not_called()

        admin_client, _ = _make_role_client(
            organization, workspace, OrganizationRoles.ADMIN, Level.ADMIN
        )
        admin_resp = admin_client.post("/agentcc/api-keys/sync/")
        assert admin_resp.status_code == 200, admin_resp.content
        assert admin_resp.json()["result"] == {"synced": 2}
        mock_bridge.sync_keys.assert_called_once()

    def test_member_cannot_change_allowed_ips_on_own_key_or_modify_other_users_key(
        self, organization, workspace, user
    ):
        member_client, member_user = _make_role_client(
            organization, workspace, OrganizationRoles.MEMBER, Level.MEMBER
        )

        own_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-member-own",
            name="member-own",
            organization=organization,
            workspace=workspace,
            user=member_user,
            metadata={"auth_allowed_ips": ["203.0.113.0/24"]},
        )
        other_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-other-user",
            name="other-user",
            organization=organization,
            workspace=workspace,
            user=user,
        )

        # Member cannot widen or clear allowed_ips even on their own key
        own_ip_patch = member_client.patch(
            f"/agentcc/api-keys/{own_key.id}/",
            {"allowed_ips": []},
            format="json",
        )
        assert own_ip_patch.status_code == 403

        # Member cannot patch, revoke, or delete another user's key
        assert (
            member_client.patch(
                f"/agentcc/api-keys/{other_key.id}/",
                {"name": "hijacked"},
                format="json",
            ).status_code
            == 403
        )
        assert (
            member_client.post(f"/agentcc/api-keys/{other_key.id}/revoke/").status_code
            == 403
        )
        assert (
            member_client.delete(f"/agentcc/api-keys/{other_key.id}/").status_code
            == 403
        )
