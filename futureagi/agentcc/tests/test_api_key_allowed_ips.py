"""Regression tests for per-key allowed_ips create, update, validation, and sync."""

from unittest.mock import MagicMock, patch

import pytest

from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import gateway_key_payload


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestAPIKeyAllowedIPs:
    def test_create_update_and_sync_allowed_ips(self, auth_client):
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
            "agentcc.services.auth_bridge.get_gateway_client", return_value=mock_client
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

            # 4. Valid PATCH updates allowed_ips and forwards to gateway
            new_ips = ["198.51.100.42"]
            ok_patch = auth_client.patch(
                f"/agentcc/api-keys/{key_id}/",
                {"allowed_ips": new_ips},
                format="json",
            )
            assert ok_patch.status_code == 200, ok_patch.json()
            assert ok_patch.json()["result"]["allowed_ips"] == new_ips
            assert mock_client.update_key.call_args.kwargs["allowed_ips"] == new_ips

            # 5. Clearing allowed_ips with [] clears stored list
            clear_patch = auth_client.patch(
                f"/agentcc/api-keys/{key_id}/",
                {"allowed_ips": []},
                format="json",
            )
            assert clear_patch.status_code == 200, clear_patch.json()
            assert clear_patch.json()["result"]["allowed_ips"] == []
            assert mock_client.update_key.call_args.kwargs["allowed_ips"] == []
