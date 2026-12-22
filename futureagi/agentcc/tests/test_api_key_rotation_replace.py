"""Tests for atomic API key replacement rotation via POST /agentcc/api-keys/."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccAPIKey
from agentcc.serializers.api_key import AgentccAPIKeyCreateSerializer


def _make_key(organization, user, **overrides):
    defaults = {
        "organization": organization,
        "user": user,
        "gateway_key_id": f"gw-key-{overrides.get('name', 'src')}",
        "key_prefix": "sk-agentcc-1",
        "name": "rotate-source",
        "owner": "owner@example.com",
        "status": AgentccAPIKey.ACTIVE,
        "allowed_models": ["gpt-4o"],
        "allowed_providers": ["openai"],
        "metadata": {"env": "prod"},
        "metadata_enforcement": "off",
    }
    defaults.update(overrides)
    return AgentccAPIKey.no_workspace_objects.create(**defaults)


@pytest.mark.unit
class TestAgentccAPIKeyCreateSerializerStrictness:
    def test_rejects_unknown_fields(self):
        serializer = AgentccAPIKeyCreateSerializer(
            data={"name": "valid-key", "unexpected_field": True}
        )
        assert not serializer.is_valid()
        assert "unexpected_field" in serializer.errors

    def test_rejects_revoke_rotated_key_without_rotates_key_id(self):
        serializer = AgentccAPIKeyCreateSerializer(
            data={"name": "valid-key", "revoke_rotated_key": True}
        )
        assert not serializer.is_valid()
        assert "revoke_rotated_key" in serializer.errors


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyAtomicRotate:
    @patch("agentcc.views.api_key.auth_bridge")
    def test_rotate_creates_replacement_revokes_source_and_returns_metadata(
        self, mock_bridge, auth_client, organization, user
    ):
        future_expiry = timezone.now() + timedelta(days=30)
        source = _make_key(
            organization,
            user,
            name="source-key",
            gateway_key_id="gw-source-1",
            expires_at=future_expiry,
        )
        replacement = _make_key(
            organization,
            user,
            name="source-key",
            gateway_key_id="gw-replacement-1",
            expires_at=future_expiry,
        )
        mock_bridge.provision_key.return_value = (replacement, "sk-agentcc-new-secret")

        def _fake_revoke(key):
            key.status = AgentccAPIKey.REVOKED
            key.save(update_fields=["status", "updated_at"])
            return key, False

        mock_bridge.revoke_key.side_effect = _fake_revoke

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "source-key",
                "owner": "owner@example.com",
                "allowed_models": ["gpt-4o"],
                "allowed_providers": ["openai"],
                "rate_limit_rpm": 60,
                "allowed_ips": ["10.0.0.0/8", "192.168.1.4"],
                "log_content": "metadata_only",
                "metadata": {"env": "prod"},
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        result = response.json()["result"]
        assert result["key"] == "sk-agentcc-new-secret"
        assert result["rotation"] == {
            "rotated_key_id": str(source.id),
            "status": AgentccAPIKey.REVOKED,
            "expiry_copied": True,
            "gateway_revocation_confirmed": True,
        }

        source.refresh_from_db()
        assert source.status == AgentccAPIKey.REVOKED
        mock_bridge.provision_key.assert_called_once()
        prov_kwargs = mock_bridge.provision_key.call_args.kwargs
        assert prov_kwargs["expires_at"] == future_expiry
        assert prov_kwargs["metadata"] == {
            "env": "prod",
            "log_content": "metadata_only",
            "rate_limit_rpm": "60",
            "allowed_ips": "10.0.0.0/8,192.168.1.4",
        }
        mock_bridge.revoke_key.assert_called_once()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_rotate_surfaces_warning_when_gateway_revoke_unconfirmed(
        self, mock_bridge, auth_client, organization, user
    ):
        source = _make_key(
            organization,
            user,
            name="gw-warn-src",
            gateway_key_id="gw-warn-src-1",
        )
        replacement = _make_key(
            organization,
            user,
            name="gw-warn-src",
            gateway_key_id="gw-warn-new-1",
        )
        mock_bridge.provision_key.return_value = (replacement, "sk-agentcc-new-2")
        mock_bridge.revoke_key.side_effect = lambda key: (key, True)

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "gw-warn-src",
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        rotation = response.json()["result"]["rotation"]
        assert rotation["status"] == AgentccAPIKey.REVOKED
        assert rotation["gateway_revocation_confirmed"] is False
        assert "gateway could not be reached" in rotation["warning"]
        source.refresh_from_db()
        assert source.status == AgentccAPIKey.REVOKED

    @patch("agentcc.views.api_key.auth_bridge")
    def test_rotate_refuses_revoked_key_without_creating_orphan(
        self, mock_bridge, auth_client, organization, user
    ):
        source = _make_key(
            organization,
            user,
            name="already-revoked",
            gateway_key_id="gw-revoked-1",
            status=AgentccAPIKey.REVOKED,
        )

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "already-revoked",
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_bridge.provision_key.assert_not_called()
        assert (
            AgentccAPIKey.no_workspace_objects.filter(
                organization=organization, status=AgentccAPIKey.ACTIVE
            ).count()
            == 0
        )

    @patch("agentcc.views.api_key.auth_bridge")
    def test_rotate_refuses_unknown_key_without_creating_orphan(
        self, mock_bridge, auth_client, organization
    ):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "missing-src",
                "rotates_key_id": "00000000-0000-0000-0000-000000000001",
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_bridge.provision_key.assert_not_called()
        assert (
            AgentccAPIKey.no_workspace_objects.filter(organization=organization).count()
            == 0
        )
