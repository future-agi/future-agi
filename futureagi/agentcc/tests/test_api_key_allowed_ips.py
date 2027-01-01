"""Regression tests for per-key allowed_ips and gateway key ownership/sync RBAC."""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import gateway_key_payload, sync_keys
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

            # 3. Invalid IP rejected on PATCH, and what the gateway does not take
            # or never matches
            for wrong in ("999.0.0.1", "10.0.0.0/255.0.0.0", "fe80::1%eth0"):
                bad_patch = auth_client.patch(
                    f"/agentcc/api-keys/{key_id}/",
                    {"allowed_ips": [wrong]},
                    format="json",
                )
                assert bad_patch.status_code == 400
                assert wrong in bad_patch.json()["message"]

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

    @pytest.mark.parametrize("as_admin", [True, False])
    def test_a_replacement_key_keeps_the_limit_of_the_key_it_replaces(
        self, organization, workspace, as_admin
    ):
        role, level = (
            (OrganizationRoles.ADMIN, Level.ADMIN)
            if as_admin
            else (OrganizationRoles.MEMBER, Level.MEMBER)
        )
        client, key_user = _make_role_client(organization, workspace, role, level)
        if not as_admin:
            WorkspaceMembership.no_workspace_objects.create(
                user=key_user,
                workspace=workspace,
                role=OrganizationRoles.WORKSPACE_MEMBER,
                level=Level.WORKSPACE_MEMBER,
                organization_membership=OrganizationMembership.no_workspace_objects.get(
                    user=key_user, organization=organization
                ),
                is_active=True,
            )
        old_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-replace-old",
            name="limited",
            organization=organization,
            user=key_user,
            # The limit was changed after the key was made: the plain copy in
            # the metadata is the one from its creation.
            metadata={
                "auth_allowed_ips": ["203.0.113.0/24"],
                "allowed_ips": "10.0.0.0/8",
            },
        )
        gateway = MagicMock()
        gateway.create_key.return_value = {
            "id": "gw-replace-new",
            "key": "sk-agentcc-replacement-secret",
            "key_prefix": "sk-agentcc-re",
        }

        with patch(
            "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway
        ):
            response = client.post(
                "/agentcc/api-keys/",
                {
                    "name": "limited",
                    "rotates_key_id": str(old_key.id),
                    "revoke_rotated_key": True,
                },
                format="json",
            )

        assert response.status_code == 201, response.json()
        assert response.json()["result"]["id"] == str(old_key.id)
        assert response.json()["result"]["allowed_ips"] == ["203.0.113.0/24"]
        assert response.json()["result"]["rotation"]["expiry_copied"] is True
        old_key.refresh_from_db()
        assert old_key.status == AgentccAPIKey.ACTIVE
        gateway.create_key.assert_not_called()
        assert gateway.import_keys.call_args.args[0][0]["allowed_ips"] == [
            "203.0.113.0/24"
        ]

    def test_an_admin_can_replace_a_key_without_its_limit(
        self, organization, workspace
    ):
        client, admin = _make_role_client(
            organization, workspace, OrganizationRoles.ADMIN, Level.ADMIN
        )
        old_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-unlimit-old",
            name="limited",
            organization=organization,
            user=admin,
            metadata={"auth_allowed_ips": ["203.0.113.0/24"]},
        )
        gateway = MagicMock()

        with patch(
            "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway
        ):
            response = client.post(
                "/agentcc/api-keys/",
                {
                    "name": "limited",
                    "allowed_ips": [],
                    "rotates_key_id": str(old_key.id),
                    "revoke_rotated_key": True,
                },
                format="json",
            )

        # In-place rotation ignores override fields and keeps stored allowed_ips.
        assert response.status_code == 201, response.json()
        assert response.json()["result"]["allowed_ips"] == ["203.0.113.0/24"]
        gateway.create_key.assert_not_called()

    def test_sync_stores_the_limits_of_a_key_only_the_gateway_holds(self, organization):
        gateway = MagicMock()
        gateway.list_keys.return_value = {
            "data": [
                {
                    "id": "gw-adopted",
                    "key_prefix": "sk-agentcc-ad",
                    "name": "adopted",
                    "status": "active",
                    "source": "sync",
                    "owner": "support@example.com",
                    "allowed_models": ["gpt-4o-mini"],
                    "allowed_providers": ["openai"],
                    "allowed_ips": ["203.0.113.0/24"],
                    "metadata_enforcement": "reject",
                    "metadata": {"org_id": str(organization.id), "env": "prod"},
                }
            ]
        }

        with patch(
            "agentcc.services.auth_bridge.get_gateway_client", return_value=gateway
        ):
            sync_keys(organization)

        adopted = AgentccAPIKey.no_workspace_objects.get(gateway_key_id="gw-adopted")
        # What the gateway is sent for this key later is what it had.
        sent = gateway_key_payload(adopted)
        assert sent["models"] == ["gpt-4o-mini"]
        assert sent["providers"] == ["openai"]
        assert sent["allowed_ips"] == ["203.0.113.0/24"]
        assert sent["metadata_enforcement"] == "reject"
        assert sent["metadata"]["env"] == "prod"
        assert adopted.owner == "support@example.com"
