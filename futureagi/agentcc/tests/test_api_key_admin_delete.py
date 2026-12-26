"""Django admin deletes on AgentccAPIKey soft-revoke instead of hard-deleting.

The gateway is told only after the transaction commits, so each admin call
runs under ``django_capture_on_commit_callbacks(execute=True)``.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory

from agentcc.admin import AgentccAPIKeyAdmin
from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import gateway_loadable_keys
from agentcc.services.gateway_client import GatewayClientError


def _make_key(organization, workspace, gateway_key_id, key_hash):
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        key_hash=key_hash,
        status=AgentccAPIKey.ACTIVE,
    )


@pytest.mark.django_db
class TestAgentccAPIKeyAdminDelete:
    def test_delete_model_soft_revokes_and_notifies_gateway(
        self, organization, workspace, django_capture_on_commit_callbacks
    ):
        key = _make_key(organization, workspace, "gw-admin-single", "a" * 64)
        model_admin = AgentccAPIKeyAdmin(AgentccAPIKey, AdminSite())
        request = RequestFactory().post("/admin/agentcc/agentccapikey/")

        mock_client = MagicMock()
        with (
            patch(
                "agentcc.services.auth_bridge.get_gateway_client",
                return_value=mock_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            model_admin.delete_model(request, key)

        mock_client.revoke_key.assert_called_once_with("gw-admin-single")

        # Row survives in DB (not hard-deleted) with REVOKED + soft-delete flags.
        stored = AgentccAPIKey.all_objects.get(pk=key.pk)
        assert stored.status == AgentccAPIKey.REVOKED
        assert stored.deleted is True
        assert stored.deleted_at is not None

        # Excluded from default manager and gateway bulk sync.
        assert not AgentccAPIKey.objects.filter(pk=key.pk).exists()
        assert not gateway_loadable_keys().filter(pk=key.pk).exists()

    def test_delete_model_still_disables_for_sync_when_gateway_unreachable(
        self, organization, workspace, django_capture_on_commit_callbacks
    ):
        key = _make_key(organization, workspace, "gw-admin-offline", "b" * 64)
        model_admin = AgentccAPIKeyAdmin(AgentccAPIKey, AdminSite())
        request = RequestFactory().post("/admin/agentcc/agentccapikey/")

        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError("unreachable")
        with (
            patch(
                "agentcc.services.auth_bridge.get_gateway_client",
                return_value=mock_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            model_admin.delete_model(request, key)

        stored = AgentccAPIKey.all_objects.get(pk=key.pk)
        assert stored.status == AgentccAPIKey.REVOKED
        assert stored.deleted is True
        assert stored.deleted_at is not None
        assert not gateway_loadable_keys().filter(pk=key.pk).exists()

    def test_delete_queryset_soft_revokes_all_selected_keys(
        self, organization, workspace, django_capture_on_commit_callbacks
    ):
        key1 = _make_key(organization, workspace, "gw-admin-bulk-1", "c" * 64)
        key2 = _make_key(organization, workspace, "gw-admin-bulk-2", "d" * 64)
        untouched = _make_key(organization, workspace, "gw-admin-keep", "e" * 64)
        model_admin = AgentccAPIKeyAdmin(AgentccAPIKey, AdminSite())
        request = RequestFactory().post("/admin/agentcc/agentccapikey/")

        qs = AgentccAPIKey.objects.filter(pk__in=[key1.pk, key2.pk])
        mock_client = MagicMock()
        with (
            patch(
                "agentcc.services.auth_bridge.get_gateway_client",
                return_value=mock_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            model_admin.delete_queryset(request, qs)

        revoked_ids = {call.args[0] for call in mock_client.revoke_key.call_args_list}
        assert revoked_ids == {"gw-admin-bulk-1", "gw-admin-bulk-2"}

        for k in (key1, key2):
            stored = AgentccAPIKey.all_objects.get(pk=k.pk)
            assert stored.status == AgentccAPIKey.REVOKED
            assert stored.deleted is True
            assert stored.deleted_at is not None

        loadable_ids = set(
            gateway_loadable_keys().values_list("gateway_key_id", flat=True)
        )
        assert "gw-admin-bulk-1" not in loadable_ids
        assert "gw-admin-bulk-2" not in loadable_ids
        assert "gw-admin-keep" in loadable_ids
        assert AgentccAPIKey.objects.filter(pk=untouched.pk).exists()
