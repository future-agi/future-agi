"""Tests that sync_keys enforces control-plane source and org boundaries."""

from unittest.mock import MagicMock, patch

import pytest

from accounts.models import Organization
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge


@pytest.mark.django_db
class TestSyncKeysSourceAndConfigBoundary:
    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_skips_config_owned_keys_without_creating_or_revoking(
        self, mock_get_client, organization
    ):
        revoked = AgentccAPIKey.objects.create(
            gateway_key_id="key_cfg_revoked",
            name="revoked-local-row",
            organization=organization,
            workspace=None,
            key_hash="a" * 64,
            key_prefix="sk-agentcc-a...",
            status=AgentccAPIKey.REVOKED,
        )
        deleted = AgentccAPIKey.objects.create(
            gateway_key_id="key_cfg_deleted",
            name="deleted-local-row",
            organization=organization,
            workspace=None,
            key_hash="b" * 64,
            key_prefix="sk-agentcc-b...",
        )
        deleted.delete()

        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_cfg_new",
                    "name": "config-owned-new",
                    "key_prefix": "sk-agentcc-c...",
                    "status": "active",
                    "source": "config",
                    "metadata": {"org_id": str(organization.id)},
                },
                {
                    "id": "key_cfg_revoked",
                    "name": "config-owned-revoked",
                    "key_prefix": "sk-agentcc-a...",
                    "status": "active",
                    "source": "config",
                    "metadata": {"org_id": str(organization.id)},
                },
                {
                    "id": "key_cfg_deleted",
                    "name": "config-owned-deleted",
                    "key_prefix": "sk-agentcc-b...",
                    "status": "active",
                    "source": "config",
                    "metadata": {"org_id": str(organization.id)},
                },
            ]
        }
        mock_get_client.return_value = mock_client

        synced = auth_bridge.sync_keys(org=organization)

        assert synced == 0
        mock_client.revoke_key.assert_not_called()
        assert not AgentccAPIKey._base_manager.filter(
            gateway_key_id="key_cfg_new"
        ).exists()
        revoked.refresh_from_db()
        assert revoked.status == AgentccAPIKey.REVOKED
        assert (
            AgentccAPIKey._base_manager.filter(
                gateway_key_id="key_cfg_deleted", deleted=True
            ).count()
            == 1
        )

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_skips_delegated_and_sourceless_gateway_entries(
        self, mock_get_client, organization
    ):
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_delegated",
                    "name": "delegated-key",
                    "key_prefix": "sk-agentcc-d...",
                    "status": "active",
                    "source": "delegated",
                    "metadata": {"org_id": str(organization.id)},
                },
                {
                    "id": "key_no_source",
                    "name": "sourceless-key",
                    "key_prefix": "sk-agentcc-n...",
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                },
            ]
        }
        mock_get_client.return_value = mock_client

        synced = auth_bridge.sync_keys(org=organization)

        assert synced == 0
        mock_client.revoke_key.assert_not_called()
        assert not AgentccAPIKey._base_manager.filter(
            gateway_key_id__in=["key_delegated", "key_no_source"]
        ).exists()

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_orphan_cleanup_never_revokes_config_owned_key(
        self, mock_get_client, organization
    ):
        auth_bridge._record_orphan_gateway_key("key_cfg_orphan")
        try:
            mock_client = MagicMock()
            mock_client.list_keys.return_value = {
                "data": [
                    {
                        "id": "key_cfg_orphan",
                        "name": "config-orphan",
                        "key_prefix": "sk-agentcc-o...",
                        "status": "active",
                        "source": "config",
                        "metadata": {"org_id": str(organization.id)},
                    }
                ]
            }
            mock_get_client.return_value = mock_client

            synced = auth_bridge.sync_keys(org=organization)

            assert synced == 0
            mock_client.revoke_key.assert_not_called()
            assert not AgentccAPIKey._base_manager.filter(
                gateway_key_id="key_cfg_orphan"
            ).exists()
        finally:
            auth_bridge._clear_orphan_gateway_key("key_cfg_orphan")

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_only_touches_control_plane_entries_for_matching_org(
        self, mock_get_client, organization
    ):
        other_org = Organization.objects.create(name="Other Sync Org")
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_sync_own",
                    "name": "own-sync-key",
                    "key_prefix": "sk-agentcc-1...",
                    "status": "active",
                    "source": "sync",
                    "metadata": {"org_id": str(organization.id)},
                },
                {
                    "id": "key_sync_other_org",
                    "name": "other-org-sync-key",
                    "key_prefix": "sk-agentcc-2...",
                    "status": "active",
                    "source": "sync",
                    "metadata": {"org_id": str(other_org.id)},
                },
                {
                    "id": "key_cfg_own",
                    "name": "own-config-key",
                    "key_prefix": "sk-agentcc-3...",
                    "status": "active",
                    "source": "config",
                    "metadata": {"org_id": str(organization.id)},
                },
            ]
        }
        mock_get_client.return_value = mock_client

        synced = auth_bridge.sync_keys(org=organization)

        assert synced == 1
        assert AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id="key_sync_own", organization=organization
        ).exists()
        assert not AgentccAPIKey._base_manager.filter(
            gateway_key_id__in=["key_sync_other_org", "key_cfg_own"]
        ).exists()
