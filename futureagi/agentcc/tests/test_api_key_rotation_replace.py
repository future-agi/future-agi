"""Tests for atomic API key replacement rotation via POST /agentcc/api-keys/."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.models import AgentccAPIKey
from agentcc.serializers.api_key import AgentccAPIKeyCreateSerializer
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import password_sign_in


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
            "rate_limits_enforced": "rate_limit_rpm",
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


def _make_member_client(organization, workspace):
    member = User.objects.create_user(
        email=f"gw-rot-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Gateway Rotation Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return member, password_sign_in(member, workspace)


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyRotateExpiryAndAudit:
    @patch("agentcc.views.api_key.auth_bridge")
    def test_rotate_records_revoked_key_name_and_id_in_audit_log(
        self, mock_bridge, auth_client, organization, user
    ):
        source = _make_key(
            organization,
            user,
            name="named-source-key",
            gateway_key_id="gw-audit-src-1",
            key_prefix="sk-agentcc-src",
        )
        replacement = _make_key(
            organization,
            user,
            name="named-replacement-key",
            gateway_key_id="gw-audit-new-1",
            key_prefix="sk-agentcc-new",
        )
        mock_bridge.provision_key.return_value = (replacement, "sk-agentcc-secret")
        mock_bridge.revoke_key.side_effect = lambda key: (key, False)

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "named-replacement-key",
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        entry = AuditLog.no_workspace_objects.get(
            target_id=source.id, action=AuditAction.GATEWAY_KEY_REVOKED
        )
        assert entry.metadata["key_name"] == "named-source-key"
        assert entry.metadata["key_prefix"] == "sk-agentcc-src"
        assert entry.metadata["gateway_key_id"] == "gw-audit-src-1"
        assert entry.metadata["rotated_to_key_id"] == str(replacement.id)
        assert entry.metadata["gateway_failed"] is False

    @patch("agentcc.views.api_key.auth_bridge")
    def test_member_rotate_refuses_later_expiry(
        self, mock_bridge, organization, workspace
    ):
        member, client = _make_member_client(organization, workspace)
        future_expiry = timezone.now() + timedelta(days=30)
        source = _make_key(
            organization,
            member,
            name="member-key-later",
            gateway_key_id="gw-member-later-1",
            expires_at=future_expiry,
        )

        response = client.post(
            "/agentcc/api-keys/",
            {
                "name": "member-key-later",
                "allowed_models": ["gpt-4o"],
                "allowed_providers": ["openai"],
                "expires_at": (future_expiry + timedelta(days=10)).isoformat(),
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mock_bridge.provision_key.assert_not_called()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_member_rotate_refuses_clearing_expiry(
        self, mock_bridge, organization, workspace
    ):
        member, client = _make_member_client(organization, workspace)
        future_expiry = timezone.now() + timedelta(days=30)
        source = _make_key(
            organization,
            member,
            name="member-key-clear",
            gateway_key_id="gw-member-clear-1",
            expires_at=future_expiry,
        )

        response = client.post(
            "/agentcc/api-keys/",
            {
                "name": "member-key-clear",
                "allowed_models": ["gpt-4o"],
                "allowed_providers": ["openai"],
                "expires_at": None,
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mock_bridge.provision_key.assert_not_called()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_member_rotate_allows_shorter_or_equal_expiry(
        self, mock_bridge, organization, workspace
    ):
        member, client = _make_member_client(organization, workspace)
        future_expiry = timezone.now() + timedelta(days=30)
        shorter_expiry = future_expiry - timedelta(days=5)
        source_shorter = _make_key(
            organization,
            member,
            name="member-key-shorter",
            gateway_key_id="gw-member-shorter-1",
            expires_at=future_expiry,
        )
        rep_shorter = _make_key(
            organization,
            member,
            name="member-key-shorter",
            gateway_key_id="gw-member-shorter-2",
            expires_at=shorter_expiry,
        )
        mock_bridge.provision_key.return_value = (rep_shorter, "sk-agentcc-short")
        mock_bridge.revoke_key.side_effect = lambda key: (key, False)

        resp_shorter = client.post(
            "/agentcc/api-keys/",
            {
                "name": "member-key-shorter",
                "allowed_models": ["gpt-4o"],
                "allowed_providers": ["openai"],
                "expires_at": shorter_expiry.isoformat(),
                "rotates_key_id": str(source_shorter.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert resp_shorter.status_code == status.HTTP_201_CREATED, resp_shorter.json()
        assert mock_bridge.provision_key.call_args.kwargs["expires_at"] == (
            shorter_expiry
        )

        source_equal = _make_key(
            organization,
            member,
            name="member-key-equal",
            gateway_key_id="gw-member-equal-1",
            expires_at=future_expiry,
        )
        rep_equal = _make_key(
            organization,
            member,
            name="member-key-equal",
            gateway_key_id="gw-member-equal-2",
            expires_at=future_expiry,
        )
        mock_bridge.provision_key.return_value = (rep_equal, "sk-agentcc-equal")

        resp_equal = client.post(
            "/agentcc/api-keys/",
            {
                "name": "member-key-equal",
                "allowed_models": ["gpt-4o"],
                "allowed_providers": ["openai"],
                "expires_at": future_expiry.isoformat(),
                "rotates_key_id": str(source_equal.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert resp_equal.status_code == status.HTTP_201_CREATED, resp_equal.json()
        assert mock_bridge.provision_key.call_args.kwargs["expires_at"] == (
            future_expiry
        )

    @patch("agentcc.views.api_key.auth_bridge")
    def test_admin_rotate_allows_later_expiry(
        self, mock_bridge, auth_client, organization, user
    ):
        future_expiry = timezone.now() + timedelta(days=30)
        extended_expiry = future_expiry + timedelta(days=15)
        source = _make_key(
            organization,
            user,
            name="admin-key-extend",
            gateway_key_id="gw-admin-extend-1",
            expires_at=future_expiry,
        )
        replacement = _make_key(
            organization,
            user,
            name="admin-key-extend",
            gateway_key_id="gw-admin-extend-2",
            expires_at=extended_expiry,
        )
        mock_bridge.provision_key.return_value = (replacement, "sk-agentcc-admin")
        mock_bridge.revoke_key.side_effect = lambda key: (key, False)

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "admin-key-extend",
                "allowed_models": ["gpt-4o"],
                "allowed_providers": ["openai"],
                "expires_at": extended_expiry.isoformat(),
                "rotates_key_id": str(source.id),
                "revoke_rotated_key": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert mock_bridge.provision_key.call_args.kwargs["expires_at"] == (
            extended_expiry
        )
