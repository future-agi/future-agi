"""
Agentcc API Tests

Tests for Agentcc gateway, API key, request log, and webhook endpoints.
Includes Phase 5.2 tests for advanced filters, search, sessions, and export.
"""

import json
import secrets
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.models import (
    AgentccAPIKey,
    AgentccCustomPropertySchema,
    AgentccGuardrailPolicy,
    AgentccOrgConfig,
    AgentccProject,
    AgentccProviderCredential,
    AgentccRequestLog,
)
from agentcc.services import analytics as analytics_service
from agentcc.services import auth_bridge
from agentcc.services.config_push import _transform_budgets
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.provider_key_hint import strip_key_hint
from agentcc.tests import test_personal_key_self_service as personal_key_tests
from agentcc.views.request_log import AgentccRequestLogViewSet
from integrations.services.credentials import CredentialManager
from tfc.utils.error_codes import get_error_message

# Register the shared fixture without shadowing an imported name in class tests.
gateway = personal_key_tests.gateway


@pytest.fixture
def gateway_id():
    """Return the virtual gateway ID used by the ViewSet."""
    return "default"


# Generated per run: a published literal would now be refused (agentcc/admin_token.py).
AGENTCC_TEST_ADMIN_TOKEN = secrets.token_hex(32)


@pytest.mark.integration
@pytest.mark.api
class TestAgentccGatewayAPI:
    """Tests for /agentcc/gateways/ endpoints."""

    def test_list_gateways_authenticated(self, auth_client, gateway_unreachable):
        response = auth_client.get("/agentcc/gateways/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert isinstance(data["result"], list)
        assert gateway_unreachable, "this path asks the gateway, which is not running"

    def test_list_gateways_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/gateways/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_create_gateway(self, auth_client):
        """Gateway creation is disabled — virtual singleton only.

        The ViewSet does not implement ``create`` so DRF returns 405.
        """
        response = auth_client.post(
            "/agentcc/gateways/",
            {
                "name": "new-gateway",
                "base_url": "http://localhost:9090",
                "admin_token": "my-token",
            },
            format="json",
        )
        assert response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def test_create_gateway_missing_name(self, auth_client):
        response = auth_client.post(
            "/agentcc/gateways/",
            {"base_url": "http://localhost:9090"},
            format="json",
        )
        assert response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def test_retrieve_gateway(self, auth_client, gateway_id, gateway_unreachable):
        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        # Virtual singleton gateway is always named "Agent Command Center Gateway".
        assert data["result"]["name"] == "Agent Command Center Gateway"
        assert gateway_unreachable, "this path asks the gateway, which is not running"

    def test_update_gateway(self, auth_client, gateway_id):
        """Gateway updates are disabled — virtual singleton only."""
        response = auth_client.put(
            f"/agentcc/gateways/{gateway_id}/",
            {"name": "updated-gw", "base_url": "http://localhost:9090"},
            format="json",
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_delete_gateway(self, auth_client, gateway_id):
        """Gateway deletion is disabled — virtual singleton only."""
        response = auth_client.delete(f"/agentcc/gateways/{gateway_id}/")
        assert response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_health_check_success(self, mock_get_client, auth_client, gateway_id):
        mock_client = MagicMock()
        mock_client.health_check.return_value = {"status": "ok"}
        mock_client.provider_health.return_value = {
            "providers": {
                "openai": {"status": "healthy", "models": ["gpt-4", "gpt-3.5-turbo"]},
            }
        }
        mock_get_client.return_value = mock_client

        response = auth_client.post(f"/agentcc/gateways/{gateway_id}/health_check/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        # The gateway view sources providers from AgentccProviderCredential
        # (the local DB), not from the gateway client — no credentials are
        # provisioned in the test fixture, so counts are zero.
        assert data["result"]["status"] == "healthy"
        assert data["result"]["provider_count"] == 0
        assert data["result"]["model_count"] == 0

    def test_health_check_rejects_body_fields(self, auth_client, gateway_id):
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/health_check/",
            {"unexpected": True},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["unexpected"] == ["Unknown field."]

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_health_check_unreachable(self, mock_get_client, auth_client, gateway_id):
        from agentcc.services.gateway_client import GatewayClientError

        mock_client = MagicMock()
        mock_client.health_check.side_effect = GatewayClientError("Connection refused")
        mock_get_client.return_value = mock_client

        response = auth_client.post(f"/agentcc/gateways/{gateway_id}/health_check/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["status"] is False
        assert data["details"]["status"] == ["unreachable"]
        from agentcc.views.gateway import HEALTH_CHECK_UNREACHABLE

        assert data["detail"] == HEALTH_CHECK_UNREACHABLE
        assert "Connection refused" not in json.dumps(response.json())

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_get_config(self, mock_get_client, auth_client, gateway_id):
        mock_client = MagicMock()
        mock_client.get_config.return_value = {"providers": ["openai"]}
        mock_get_client.return_value = mock_client

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/config/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # View returns providers as a dict keyed by provider name, sourced
        # from AgentccProviderCredential (empty in this test).
        assert isinstance(data["result"]["providers"], dict)
        assert "gateway" in data["result"]

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_get_providers(self, mock_get_client, auth_client, gateway_id):
        mock_client = MagicMock()
        mock_client.provider_health.return_value = {
            "providers": {"openai": {"status": "healthy"}}
        }
        mock_get_client.return_value = mock_client

        response = auth_client.get(f"/agentcc/gateways/{gateway_id}/providers/")
        assert response.status_code == status.HTTP_200_OK

    @patch("agentcc.views.gateway.push_org_config", return_value=False)
    def test_gateway_provider_action_lifecycle(
        self, mock_push_config, auth_client, gateway_id, organization, provider_dns
    ):
        dns = provider_dns({"api.example.com": ["93.184.215.14"]})
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-provider/",
            {
                "name": "api_gateway_action_provider",
                "config": {
                    "api_key": "sk-gateway-action-secret",
                    "display_name": "Gateway Action Provider",
                    "api_format": "openai",
                    "models": ["gpt-4o-mini"],
                    "default_timeout": 17,
                    "max_concurrent": 3,
                    "conn_pool_size": 5,
                    "base_url": "https://api.example.com/v1",
                    "api_path_prefix": "",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["provider"] == "api_gateway_action_provider"
        assert result["action"] == "updated"
        assert result["gateway_synced"] is False

        credential = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization,
            provider_name="api_gateway_action_provider",
            deleted=False,
        )
        assert credential.display_name == "Gateway Action Provider"
        assert credential.models_list == ["gpt-4o-mini"]
        assert credential.default_timeout_seconds == 17
        assert strip_key_hint(credential.extra_config) == {"api_path_prefix": ""}
        assert CredentialManager.decrypt(credential.encrypted_credentials) == {
            "api_key": "sk-gateway-action-secret"
        }

        remove = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/remove-provider/",
            {"name": "api_gateway_action_provider"},
            format="json",
        )

        assert remove.status_code == status.HTTP_200_OK, remove.json()
        removed = remove.json()["result"]
        assert removed["provider"] == "api_gateway_action_provider"
        assert removed["action"] == "removed"
        credential.refresh_from_db()
        assert credential.deleted is True
        assert credential.deleted_at is not None
        assert mock_push_config.call_count == 2
        # The URL check resolved it, answered by the stub.
        assert "api.example.com" in [c.args[0] for c in dns.call_args_list]

    @patch("agentcc.views.gateway.push_org_config", return_value=False)
    def test_gateway_guardrail_actions_create_versioned_config(
        self, mock_push_config, auth_client, gateway_id, organization
    ):
        before_count = AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization,
            deleted=False,
        ).count()

        update = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-guardrail/",
            {
                "name": "api_gateway_action_guardrail",
                "config": {
                    "enabled": True,
                    "action": "flag",
                    "stage": "pre",
                    "threshold": 0.42,
                    "mode": "sync",
                    "config": {"source": "api-test"},
                },
            },
            format="json",
        )

        assert update.status_code == status.HTTP_200_OK, update.json()
        update_result = update.json()["result"]
        assert update_result["guardrail"] == "api_gateway_action_guardrail"
        assert update_result["action"] == "updated"
        assert update_result["gateway_synced"] is False

        toggle = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/toggle-guardrail/",
            {"name": "api_gateway_action_guardrail", "enabled": False},
            format="json",
        )

        assert toggle.status_code == status.HTTP_200_OK, toggle.json()
        toggle_result = toggle.json()["result"]
        assert toggle_result["guardrail"] == "api_gateway_action_guardrail"
        assert toggle_result["enabled"] is False

        active_config = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization,
            is_active=True,
            deleted=False,
        )
        rules = active_config.guardrails["rules"]
        rule = next(
            item for item in rules if item["name"] == "api_gateway_action_guardrail"
        )
        assert rule["enabled"] is False
        assert rule["threshold"] == 0.42
        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization,
                deleted=False,
            ).count()
            == before_count + 2
        )
        assert mock_push_config.call_count == 2

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_gateway_batch_and_mcp_guard_paths_do_not_dispatch_unowned_work(
        self, mock_get_client, auth_client, gateway_id, settings
    ):
        settings.AGENTCC_DELEGATED_BATCH_ENABLED = False
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        empty_submit = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/submit-batch/",
            {"requests": []},
            format="json",
        )
        assert empty_submit.status_code == status.HTTP_409_CONFLICT
        assert empty_submit.json()["code"] == "feature_unavailable_733"
        assert empty_submit.json()["known_issue"] == "KI-733-BATCH"
        mock_get_client.assert_not_called()
        mock_client.submit_batch.assert_not_called()
        mock_client.submit_delegated_batch.assert_not_called()
        mock_client.create_key.assert_not_called()

        # Opt-in still validates the same empty request without dispatching it.
        settings.AGENTCC_DELEGATED_BATCH_ENABLED = True
        enabled_empty = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/submit-batch/",
            {"requests": []},
            format="json",
        )
        assert enabled_empty.status_code == status.HTTP_400_BAD_REQUEST
        mock_client.submit_batch.assert_not_called()
        mock_client.submit_delegated_batch.assert_not_called()
        mock_client.create_key.assert_not_called()
        settings.AGENTCC_DELEGATED_BATCH_ENABLED = False

        missing_batch = auth_client.get(f"/agentcc/gateways/{gateway_id}/get-batch/")
        assert missing_batch.status_code == status.HTTP_400_BAD_REQUEST
        mock_client.get_batch.assert_not_called()

        unknown_batch = auth_client.get(
            f"/agentcc/gateways/{gateway_id}/get-batch/?batch_id=unknown-batch"
        )
        assert unknown_batch.status_code == status.HTTP_404_NOT_FOUND
        mock_client.get_batch.assert_not_called()

        unknown_cancel = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/cancel-batch/",
            {"batch_id": "unknown-batch"},
            format="json",
        )
        assert unknown_cancel.status_code == status.HTTP_404_NOT_FOUND
        mock_client.cancel_batch.assert_not_called()

        no_mcp = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/test-mcp-tool/",
            {"name": "echo", "arguments": {"message": "hello"}},
            format="json",
        )
        assert no_mcp.status_code == status.HTTP_400_BAD_REQUEST
        mock_client.mcp_test_tool.assert_not_called()

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_gateway_batch_submit_requires_an_organization(
        self, mock_get_client, auth_client, gateway_id
    ):
        from agentcc.views.gateway import AgentccGatewayViewSet

        with patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=""):
            submit = auth_client.post(
                f"/agentcc/gateways/{gateway_id}/submit-batch/",
                {"requests": [{"model": "m"}]},
                format="json",
            )
        assert submit.status_code == status.HTTP_403_FORBIDDEN
        mock_get_client.return_value.submit_batch.assert_not_called()

    @pytest.mark.parametrize(
        ("cached_org", "caller_org", "allowed"),
        [
            ("", "", True),
            (None, "", False),
            ("", "org-a", False),
            ("org-a", "", False),
            ("org-a", "org-b", False),
        ],
    )
    @patch("agentcc.views.gateway.get_gateway_client")
    def test_legacy_batch_access_requires_a_matching_cache_entry(
        self, mock_get_client, auth_client, gateway_id, cached_org, caller_org, allowed
    ):
        from agentcc.views.gateway import AgentccGatewayViewSet

        client = mock_get_client.return_value
        client.get_batch.return_value = {"batch_id": "old"}
        client.cancel_batch.return_value = {"batch_id": "old"}
        with (
            patch.object(
                AgentccGatewayViewSet, "_current_org_id", return_value=caller_org
            ),
            patch("agentcc.views.gateway.cache") as mock_cache,
        ):
            mock_cache.get.return_value = cached_org
            get = auth_client.get(
                f"/agentcc/gateways/{gateway_id}/get-batch/?batch_id=old"
            )
            cancel = auth_client.post(
                f"/agentcc/gateways/{gateway_id}/cancel-batch/",
                {"batch_id": "old"},
                format="json",
            )
        if allowed:
            assert get.status_code == cancel.status_code == status.HTTP_200_OK
            client.get_batch.assert_called_once_with("old", owner=cached_org)
            client.cancel_batch.assert_called_once_with("old", owner=cached_org)
        else:
            assert get.status_code == cancel.status_code == status.HTTP_404_NOT_FOUND
            client.get_batch.assert_not_called()
            client.cancel_batch.assert_not_called()

    @patch("agentcc.views.gateway.get_gateway_client")
    def test_gateway_batch_calls_send_the_organization_as_owner(
        self, mock_get_client, auth_client, gateway_id
    ):
        from agentcc.views.gateway import AgentccGatewayViewSet

        mock_client = MagicMock()
        mock_client.submit_batch.return_value = {"batch_id": "batch-owner-1"}
        mock_client.get_batch.return_value = {"batch_id": "batch-owner-1"}
        mock_client.cancel_batch.return_value = {"batch_id": "batch-owner-1"}
        mock_get_client.return_value = mock_client
        with (
            patch.object(
                AgentccGatewayViewSet,
                "_current_org_id",
                return_value="org-owner-1",
            ),
            patch("agentcc.views.gateway.cache") as mock_cache,
        ):
            mock_cache.get.return_value = "org-owner-1"
            submit = auth_client.post(
                f"/agentcc/gateways/{gateway_id}/submit-batch/",
                {"requests": [{"model": "m"}]},
                format="json",
            )
            assert submit.status_code == status.HTTP_200_OK
            get = auth_client.get(
                f"/agentcc/gateways/{gateway_id}/get-batch/?batch_id=batch-owner-1"
            )
            assert get.status_code == status.HTTP_200_OK
            cancel = auth_client.post(
                f"/agentcc/gateways/{gateway_id}/cancel-batch/",
                {"batch_id": "batch-owner-1"},
                format="json",
            )
            assert cancel.status_code == status.HTTP_200_OK
        assert mock_client.submit_batch.call_args.kwargs["owner"] == "org-owner-1"
        assert mock_client.get_batch.call_args.kwargs["owner"] == "org-owner-1"
        assert mock_client.cancel_batch.call_args.kwargs["owner"] == "org-owner-1"

    def test_retrieve_gateway_unauthenticated(self, api_client, gateway_id):
        response = api_client.get(f"/agentcc/gateways/{gateway_id}/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_providers_unauthenticated(self, api_client, gateway_id):
        response = api_client.get(f"/agentcc/gateways/{gateway_id}/providers/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_providers_when_gateway_client_unreachable(
        self, auth_client, gateway_id
    ):
        from agentcc.services.gateway_client import GatewayClientError

        with patch("agentcc.views.gateway.get_gateway_client") as mock_get:
            mock_client = MagicMock()
            mock_client.provider_health.side_effect = GatewayClientError("down")
            mock_get.return_value = mock_client

            response = auth_client.get(f"/agentcc/gateways/{gateway_id}/providers/")
        assert response.status_code == status.HTTP_200_OK
        # The read also counts the providers the push leaves out (none here).
        assert response.json()["result"] == {
            "providers": [],
            "refused_provider_count": 0,
        }

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_reload_happy_path_pushes_current_config(
        self, mock_push, auth_client, gateway_id, organization
    ):
        # Seed an active org config so _push_current_config has something to push.
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )
        response = auth_client.post(f"/agentcc/gateways/{gateway_id}/reload/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_synced"] is True

    def test_reload_unauthenticated(self, api_client, gateway_id):
        response = api_client.post(f"/agentcc/gateways/{gateway_id}/reload/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    @patch("agentcc.views.gateway.push_org_config", return_value=False)
    def test_reload_when_gateway_unreachable_reports_warning(
        self, mock_push, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )
        response = auth_client.post(f"/agentcc/gateways/{gateway_id}/reload/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["gateway_synced"] is False
        assert "gateway_warning" in response.json()["result"]

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_provider_standalone_creates_credential(
        self, mock_push, auth_client, gateway_id, organization, provider_dns
    ):
        dns = provider_dns({"api.openai.com": ["104.18.6.192"]})
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-provider/",
            {
                "name": "standalone-openai",
                "config": {
                    "api_key": "sk-standalone",
                    "display_name": "Standalone OpenAI",
                    "api_format": "openai",
                    "models": ["gpt-4o"],
                    "default_timeout": 20,
                    "max_concurrent": 4,
                    "conn_pool_size": 6,
                    "base_url": "https://api.openai.com/v1",
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization,
            provider_name="standalone-openai",
            deleted=False,
        ).exists()
        # The URL check resolved it, answered by the stub.
        assert "api.openai.com" in [c.args[0] for c in dns.call_args_list]

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    @patch("agentcc.views.gateway._prepare_vertex_provider_config")
    def test_update_vertex_provider_encrypts_pasted_json(
        self,
        mock_prepare,
        mock_push,
        auth_client,
        gateway_id,
        organization,
        provider_dns,
    ):
        dns = provider_dns({"us-central1-aiplatform.googleapis.com": ["93.184.215.14"]})
        mock_prepare.return_value = {
            "base_url": (
                "https://us-central1-aiplatform.googleapis.com/v1beta1/"
                "projects/demo-project/locations/us-central1"
            ),
            "api_format": "gemini",
            "models": ["gemini-3.7-flash"],
            "service_account_json": '{"type":"service_account"}',
        }
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-provider/",
            {"name": "vertex", "config": {"gcp_project": "demo-project"}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        credential = AgentccProviderCredential.no_workspace_objects.get(
            organization=organization, provider_name="vertex", deleted=False
        )
        assert CredentialManager.decrypt(bytes(credential.encrypted_credentials)) == {
            "service_account_json": '{"type":"service_account"}'
        }
        assert "service_account_json" not in credential.extra_config
        # The URL check resolved it, answered by the stub.
        assert "us-central1-aiplatform.googleapis.com" in [
            c.args[0] for c in dns.call_args_list
        ]

    def test_update_vertex_provider_rejects_invalid_pasted_json(
        self, auth_client, gateway_id, organization
    ):
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-provider/",
            {
                "name": "vertex",
                "config": {
                    "gcp_project": "demo-project",
                    "gcp_location": "us-central1",
                    "service_account_json": "not-json",
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not AgentccProviderCredential.no_workspace_objects.filter(
            organization=organization, provider_name="vertex", deleted=False
        ).exists()

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_remove_provider_standalone_soft_deletes(
        self, mock_push, auth_client, gateway_id, organization
    ):
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=organization,
            provider_name="to-remove",
            display_name="To Remove",
            encrypted_credentials=b"placeholder",
            api_format="openai",
        )
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/remove-provider/",
            {"name": "to-remove"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        cred.refresh_from_db()
        assert cred.deleted is True

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_patches_active_row_and_bumps_version(
        self, mock_push, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            routing={"strategy": "round_robin"},
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-config/",
            {"cache": {"enabled": True, "default_ttl": 60}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["version"] == 2  # bump
        assert result["gateway_synced"] is True
        mock_push.assert_called_once()

        new_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        # Patched field applied, untouched field preserved.
        assert new_active.cache == {"enabled": True, "default_ttl": 60}
        assert new_active.routing == {"strategy": "round_robin"}
        assert new_active.version == 2

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_after_rollback_takes_the_next_free_version(
        self, mock_push, auth_client, gateway_id, organization
    ):
        # State after a rollback from v3 to v1: the active version is not the
        # highest one.
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )
        for version in (2, 3):
            AgentccOrgConfig.no_workspace_objects.create(
                organization=organization, version=version, is_active=False
            )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-config/",
            {"cache": {"enabled": True}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["version"] == 4
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert active.version == 4
        assert active.cache == {"enabled": True}

    def test_update_config_rejects_unknown_field(
        self, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/update-config/",
            {"not_a_real_field": {"x": 1}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_set_budget_writes_level_and_bumps_version(
        self, mock_push, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, budgets={}
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/set-budget/",
            {
                "level": "org_limit",
                "config": {"limit": 100, "alert_threshold": 80, "on_exceed": "warn"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["budget"] == "org_limit"
        assert result["action"] == "set"
        assert result["gateway_synced"] is True

        new_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert new_active.budgets  # not empty
        assert new_active.budgets["enabled"] is True
        assert new_active.version == 2

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_set_budget_turns_enforcement_on_when_budgets_start_disabled(
        self, mock_push, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            budgets={"enabled": False},
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/set-budget/",
            {
                "level": "org_limit",
                "config": {"limit": 100, "on_exceed": "block"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        new_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert new_active.budgets["enabled"] is True
        assert new_active.budgets["org_limit"] == {
            "limit": 100,
            "on_exceed": "block",
        }
        # The gateway receives the switch with the limit it now enforces.
        gateway_budgets = _transform_budgets(new_active.budgets)
        assert gateway_budgets["enabled"] is True
        assert gateway_budgets["org_limit"] == 100
        assert gateway_budgets["hard_limit"] is True

    def test_set_budget_rejects_missing_fields(
        self, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )

        # Empty body: reject_unknown_fields=True, so validator rejects.
        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/set-budget/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_remove_budget_strips_level_and_bumps_version(
        self, mock_push, auth_client, gateway_id, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            budgets={
                "org_limit": {"limit": 100, "on_exceed": "warn"},
                "hard_limit": {"limit": 150, "on_exceed": "block"},
            },
        )

        response = auth_client.post(
            f"/agentcc/gateways/{gateway_id}/remove-budget/",
            {"level": "org_limit"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["budget"] == "org_limit"
        assert result["action"] == "removed"

        new_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert "org_limit" not in new_active.budgets
        assert "hard_limit" in new_active.budgets  # other levels preserved
        assert new_active.version == 2


@pytest.mark.integration
@pytest.mark.api
class TestAgentccGuardrailPolicyAPI:
    """Tests for /agentcc/guardrail-policies/ generated endpoints."""

    @patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
    def test_guardrail_policy_put_preserves_encrypted_check_secret(
        self, mock_sync, auth_client, organization
    ):
        raw_secret = "sk-guardrail-policy-put-secret"
        check_name = "contract_guardrail_check"
        name = f"contract_guardrail_put_{str(organization.id)[:8]}"

        created = auth_client.post(
            "/agentcc/guardrail-policies/",
            {
                "name": name,
                "description": "Create through generated policy contract test.",
                "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                "mode": AgentccGuardrailPolicy.MODE_MONITOR,
                "is_active": False,
                "priority": 501,
                "checks": [
                    {
                        "name": check_name,
                        "type": "regex",
                        "enabled": True,
                        "config": {
                            "pattern": "contract-create",
                            "api_key": raw_secret,
                        },
                    }
                ],
            },
            format="json",
        )

        assert created.status_code == status.HTTP_200_OK, created.json()
        created_result = created.json()["result"]
        assert raw_secret not in json.dumps(created_result)
        assert created_result["checks"][0]["config"]["api_key"] == "__encrypted__"

        policy = AgentccGuardrailPolicy.no_workspace_objects.get(
            id=created_result["id"], organization=organization
        )
        assert policy.checks[0]["config"]["api_key"] == "__encrypted__"
        assert CredentialManager.decrypt(policy.encrypted_check_configs) == {
            check_name: {"api_key": raw_secret}
        }

        updated = auth_client.put(
            f"/agentcc/guardrail-policies/{policy.id}/",
            {
                "name": name,
                "description": "Full PUT update preserves encrypted secret.",
                "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                "mode": AgentccGuardrailPolicy.MODE_ENFORCE,
                "is_active": True,
                "priority": 502,
                "applied_keys": [],
                "applied_projects": [],
                "checks": [
                    {
                        "name": check_name,
                        "type": "regex",
                        "enabled": True,
                        "config": {
                            "pattern": "contract-put",
                            "api_key": "__encrypted__",
                        },
                    }
                ],
            },
            format="json",
        )

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        updated_result = updated.json()["result"]
        assert updated_result["mode"] == AgentccGuardrailPolicy.MODE_ENFORCE
        assert updated_result["priority"] == 502
        assert raw_secret not in json.dumps(updated_result)
        assert updated_result["checks"][0]["config"]["api_key"] == "__encrypted__"
        assert updated_result["gateway_synced"] is False

        policy.refresh_from_db()
        assert policy.checks[0]["config"]["pattern"] == "contract-put"
        assert CredentialManager.decrypt(policy.encrypted_check_configs) == {
            check_name: {"api_key": raw_secret}
        }
        assert mock_sync.call_count == 2

    @patch("agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False)
    def test_guardrail_policy_apply_is_refused_and_changes_nothing(
        self, mock_sync, auth_client, organization, workspace
    ):
        # The gateway runs only global policies, so
        # apply used to take the policy away from every key. It now answers
        # 400 scoped_policy_not_supported and leaves the policy as it was.
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name=f"contract_guardrail_apply_{str(organization.id)[:8]}",
            description="Apply route contract test.",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            mode=AgentccGuardrailPolicy.MODE_MONITOR,
            is_active=True,
            priority=503,
            checks=[],
        )
        api_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            gateway_key_id=f"contract-guardrail-apply-{policy.id}",
            key_prefix="pk-apply",
            key_hash="hash",
            name="contract guardrail apply key",
            owner="api-test",
            status=AgentccAPIKey.ACTIVE,
            allowed_models=[],
            allowed_providers=[],
            metadata={},
        )

        response = auth_client.post(
            f"/agentcc/guardrail-policies/{policy.id}/apply/",
            {"key_ids": [str(api_key.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "scoped_policy_not_supported"

        policy.refresh_from_db()
        assert policy.scope == AgentccGuardrailPolicy.SCOPE_GLOBAL
        assert policy.applied_keys == []
        assert mock_sync.call_count == 0


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyAPI:
    """Tests for /agentcc/api-keys/ endpoints."""

    @pytest.fixture
    def auth_client(self, user, organization, workspace):
        from agentcc.tests.test_personal_key_self_service import session_client

        return session_client(user, organization, workspace)

    def test_list_api_keys_authenticated(self, auth_client):
        response = auth_client.get("/agentcc/api-keys/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True

    def test_list_api_keys_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/api-keys/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_create_api_key(
        self, session_auth_client, gateway_id, organization, user, gateway
    ):
        # Exercise local issuance and its audit; only the remote import is fake.
        auth_client = session_auth_client

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "gateway_id": str(gateway_id),
                "name": "new-key",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["status"] is True
        assert "key" in data["result"]  # Raw key only on creation
        key = AgentccAPIKey.no_workspace_objects.get(pk=data["result"]["id"])
        assert key.name == "new-key"
        assert key.organization_id == organization.pk
        assert key.user_id == user.pk
        assert key.workspace_id is None
        assert key.status == AgentccAPIKey.ACTIVE
        gateway.import_committed_key.assert_called_once()
        assert (
            gateway.import_committed_key.call_args.args[0]["id"] == key.gateway_key_id
        )

    def test_create_api_key_missing_gateway(self, session_auth_client, gateway):
        import base64

        from django.db import transaction

        # The shared gateway fixture uses transactional_db: a partial commit
        # must remain visible, not disappear inside pytest's ambient transaction.
        using = AgentccAPIKey.no_workspace_objects.select_for_update().db
        connection = transaction.get_connection(using)
        assert connection.get_autocommit() and not connection.in_atomic_block
        keys = AgentccAPIKey.unscoped_objects.using(using)
        existing_ids = set(keys.values_list("pk", flat=True))

        # Fail local client acquisition, before any remote create/import call.
        # Match the shared fixture's resolved bridge, not a stale module import.
        bridge = resolve("/agentcc/api-keys/").func.cls.create.__globals__[
            "auth_bridge"
        ]
        creation_transaction = resolve(
            "/agentcc/api-keys/"
        ).func.cls.create.__globals__["key_creation_transaction"]
        issuance_type = creation_transaction.__wrapped__.__globals__["Issuance"]
        issue_key = issuance_type.provision_key
        issued_keys = []

        def capture_issued_key(issuance, *args, **kwargs):
            # Preserve real generation, persistence and the returned plaintext;
            # observe the resolved issuance path rather than replace its output.
            issued = issue_key(issuance, *args, **kwargs)
            issued_keys.append(issued)
            return issued

        with (
            patch.object(issuance_type, "provision_key", new=capture_issued_key),
            patch.object(
                bridge,
                "get_gateway_client",
                side_effect=GatewayClientError("Gateway unavailable", status_code=503),
            ) as get_client,
            patch.object(
                bridge, "provision_key", wraps=bridge.provision_key
            ) as provision_key,
        ):
            response = session_auth_client.post(
                "/agentcc/api-keys/",
                {"name": "test-key"},
                format="json",
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        data = response.json()
        # This branch returns the literal code, not the generic 503 envelope.
        # Exact equality also rejects secret-bearing fields at any nesting level.
        assert data == {"code": "KEY_PROVISIONING_FAILED"}
        assert "key" not in data
        assert "gateway_key_id" not in data
        assert "secret" not in data
        assert b"sk-" not in response.content.lower()

        get_client.assert_called_once_with()
        gateway.create_key.assert_not_called()
        gateway.import_committed_key.assert_not_called()
        gateway.import_keys.assert_not_called()
        provision_key.assert_not_called()
        assert gateway.mock_calls == []
        assert connection.get_autocommit() and not connection.in_atomic_block
        # The committed write-ahead identity survives, but is never usable.
        leftover_keys = list(keys.exclude(pk__in=existing_ids))
        assert len(leftover_keys) == 1
        failed_key = leftover_keys[0]
        assert failed_key.name == "test-key"
        # No failed-state write is injected: this path must finish FAILED,
        # not ACTIVE or the nonterminal PENDING fallback.
        assert failed_key.status == AgentccAPIKey.FAILED
        assert failed_key.status not in (AgentccAPIKey.ACTIVE, AgentccAPIKey.PENDING)

        listed = session_auth_client.get("/agentcc/api-keys/")
        assert listed.status_code == status.HTTP_200_OK
        listed_data = listed.json()
        assert listed_data["status"] is True
        assert all(
            item["status"] == AgentccAPIKey.FAILED
            for item in listed_data["result"]
            if item["id"] == str(failed_key.pk)
        )

        # Use the real hash-loading auth bridge, not a test-only status filter:
        # services/auth_bridge.py:90-130 feeds views/api_key_bulk.py:96-97;
        # agentcc-gateway/internal/auth/keystore.go:303-318 resolves presented
        # keys by the same SHA-256 hash. This checks the Django bridge, not Go.
        loadable = bridge.gateway_loadable_keys().using(using)
        assert not loadable.filter(pk=failed_key.pk).exists()
        assert loadable.filter(key_hash=failed_key.key_hash).first() is None

        # Call the real sync endpoint: api_key_bulk.py:98-121 selects FAILED
        # rows for negative reconciliation. Only its test admin token is fake;
        # the retirement selection, database and response are not mocked.
        bulk_path = "/agentcc/api-keys/bulk/"
        bulk_view = resolve(bulk_path).func.cls
        permission_globals = bulk_view.permission_classes[0].has_permission.__globals__
        with patch.dict(
            permission_globals, AGENTCC_ADMIN_TOKEN=AGENTCC_TEST_ADMIN_TOKEN
        ):
            synced = APIClient().get(
                bulk_path,
                HTTP_AUTHORIZATION=f"Bearer {AGENTCC_TEST_ADMIN_TOKEN}",
            )
        assert synced.status_code == status.HTTP_200_OK
        synced_data = synced.json()
        assert synced_data["status"] is True
        assert synced_data["snapshot"]["complete"] is True
        assert {
            "id": failed_key.gateway_key_id,
            "key_hash": failed_key.key_hash.lower(),
        } in synced_data["retired"]
        assert all(
            item["id"] != failed_key.gateway_key_id
            and item["key_hash"] != failed_key.key_hash
            for item in synced_data["result"]
        )
        assert gateway.mock_calls == []

        # Only the one-way digest and short display prefix may retain key-derived
        # material. The unchanged retirement check above requires the ID/hash pair.
        issued_key_count = len(issued_keys)
        assert issued_key_count == 1
        issued_key, raw_key = issued_keys[0]
        assert issued_key.pk == failed_key.pk
        raw_key_is_nonempty = isinstance(raw_key, str) and bool(raw_key)
        assert raw_key_is_nonempty
        raw_bytes = raw_key.encode()
        reversible_forms = (
            raw_key,
            base64.b64encode(raw_bytes).decode("ascii"),
            base64.urlsafe_b64encode(raw_bytes).decode("ascii"),
            raw_bytes.hex(),
            raw_bytes.hex().upper(),
        )
        # Assert booleans so failure messages do not print the captured plaintext.
        product_hash = issue_key.__globals__["hashlib"].sha256
        hash_is_one_way_digest = (
            failed_key.key_hash == product_hash(raw_bytes).hexdigest()
            and failed_key.key_hash not in reversible_forms
        )
        assert hash_is_one_way_digest

        display_bridge = issue_key.__globals__["auth_bridge"]
        prefix = failed_key.key_prefix
        prefix_is_short = (
            prefix == display_bridge.display_key_prefix(raw_key)
            and 0 < len(prefix) <= failed_key._meta.get_field("key_prefix").max_length
            and len(prefix) < len(raw_key)
        )
        assert prefix_is_short
        # The product display is a strict leading prefix, ellipsis, and four
        # trailing characters, never the omitted middle of the generated key.
        prefix_head, ellipsis, prefix_tail = prefix.partition("…")
        prefix_is_redacted = (
            ellipsis == "…"
            and len(prefix_head)
            == len(display_bridge.GATEWAY_KEY_SCHEME)
            + display_bridge.SHOWN_KEY_CHARACTERS
            and len(prefix_tail) == display_bridge.SHOWN_KEY_CHARACTERS
            and raw_key.startswith(prefix_head)
            and raw_key.endswith(prefix_tail)
            and len(prefix_head) + len(prefix_tail) < len(raw_key)
        )
        assert prefix_is_redacted

        for field in failed_key._meta.concrete_fields:
            stored = json.dumps(field.value_from_object(failed_key), default=str)
            contains_recoverable_key = any(
                value in stored for value in reversible_forms
            )
            assert not contains_recoverable_key, field.name
            if field.name not in ("key_hash", "key_prefix"):
                contains_key_derivative = (
                    failed_key.key_hash in stored or json.dumps(prefix)[1:-1] in stored
                )
                assert not contains_key_derivative, field.name
        response_contains_key = any(
            value.encode() in response.content for value in reversible_forms
        )
        assert not response_contains_key

    def test_create_api_key_uses_active_workspace_project(
        self,
        session_auth_client,
        organization,
        workspace,
        user,
        gateway,
    ):
        auth_client = session_auth_client
        project = AgentccProject.no_workspace_objects.create(
            name="api-key-active-project",
            organization=organization,
            workspace=workspace,
        )
        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "project-key",
                "project_id": str(project.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        gateway.import_committed_key.assert_called_once()
        api_key = AgentccAPIKey.no_workspace_objects.get(
            pk=response.json()["result"]["id"]
        )
        assert api_key.project_id == project.pk
        assert api_key.user_id == user.pk
        assert api_key.organization_id == organization.pk
        assert api_key.workspace_id is None
        assert api_key.status == AgentccAPIKey.ACTIVE

    @patch("agentcc.views.api_key.auth_bridge")
    def test_create_api_key_rejects_same_org_other_workspace_project(
        self,
        mock_bridge,
        session_auth_client,
        organization,
        workspace,
        user,
    ):
        auth_client = session_auth_client
        other_workspace = Workspace.no_workspace_objects.create(
            name="AgentCC API key hidden workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_project = AgentccProject.no_workspace_objects.create(
            name="api-key-hidden-project",
            organization=organization,
            workspace=other_workspace,
        )

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "hidden-project-key",
                "project_id": str(hidden_project.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        mock_bridge.provision_key.assert_not_called()

    def test_list_api_keys_filter_by_gateway(
        self, auth_client, gateway_id, organization, workspace
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="gw-k1",
            name="key1",
            organization=organization,
            workspace=workspace,
        )
        response = auth_client.get(f"/agentcc/api-keys/?gateway_id={gateway_id}")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["result"]) >= 1

    def test_revoke_api_key(
        self, auth_client, gateway_id, organization, workspace, user, gateway
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-revoke",
            name="to-revoke",
            organization=organization,
            workspace=workspace,
        )
        # The shared gateway fixture permits the real audited commit and mocks
        # only remote confirmation, not the obsolete auth_bridge.revoke_key seam.
        response = auth_client.post(f"/agentcc/api-keys/{key.id}/revoke/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["result"]["gateway_revocation_confirmed"] is True
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.REVOKED
        gateway.revoke_key_confirmed.assert_called_once_with("gw-revoke")
        gateway.revoke_key.assert_not_called()
        event = AuditLog.no_workspace_objects.using(key._state.db).get(
            target_id=key.pk, action=AuditAction.GATEWAY_KEY_REVOKED
        )
        assert event.organization_id == organization.pk
        assert event.actor_id == user.pk

    @patch("agentcc.views.api_key.auth_bridge")
    def test_put_api_key_uses_gateway_update_bridge(
        self, mock_bridge, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-put",
            key_prefix="pk-put",
            name="put-original",
            owner="before",
            organization=organization,
            workspace=workspace,
            allowed_models=["gpt-4o"],
            metadata={"before": True},
        )

        def update_key(api_key, **kwargs):
            for field, value in kwargs.items():
                setattr(api_key, field, value)
            api_key.save(
                update_fields=[*kwargs.keys(), "updated_at"],
            )
            return api_key

        mock_bridge.update_key.side_effect = update_key

        response = auth_client.put(
            f"/agentcc/api-keys/{key.id}/",
            {
                "name": "put-updated",
                "owner": "after",
                "allowed_models": ["gpt-4o-mini"],
                "metadata": {"updated": True},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_bridge.update_key.assert_called_once()
        assert mock_bridge.update_key.call_args.args[0] == key
        assert mock_bridge.update_key.call_args.kwargs == {
            "name": "put-updated",
            "owner": "after",
            "allowed_models": ["gpt-4o-mini"],
            "metadata": {"updated": True},
        }
        key.refresh_from_db()
        assert key.name == "put-updated"
        assert key.owner == "after"
        assert key.allowed_models == ["gpt-4o-mini"]
        assert key.metadata == {"updated": True}
        assert key.status == AgentccAPIKey.ACTIVE

        bad_response = auth_client.put(
            f"/agentcc/api-keys/{key.id}/",
            {"status": AgentccAPIKey.REVOKED},
            format="json",
        )
        assert bad_response.status_code == status.HTTP_400_BAD_REQUEST
        assert mock_bridge.update_key.call_count == 1
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.ACTIVE

    def test_retrieve_api_key_returns_key_metadata(
        self, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-retrieve",
            key_prefix="pk-retrieve",
            name="retrieve-me",
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.get(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["id"] == str(key.id)
        assert data["name"] == "retrieve-me"
        assert data["gateway_key_id"] == "gw-retrieve"
        # Raw key is never rehydrated on retrieve; only the prefix survives.
        assert "key" not in data
        assert data["key_prefix"] == "pk-retrieve"

    def test_retrieve_api_key_unauthenticated(
        self, api_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-retrieve-unauth",
            name="unauth",
            organization=organization,
            workspace=workspace,
        )

        response = api_client.get(f"/agentcc/api-keys/{key.id}/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_destroy_api_key_removes_row(
        self, mock_get_client, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-destroy",
            name="destroy-me",
            organization=organization,
            workspace=workspace,
        )
        mock_get_client.return_value = MagicMock()

        response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_204_NO_CONTENT,
        )
        # DELETE either soft-deletes (deleted=True) or hard-deletes; either way
        # the key must not appear on a subsequent list call.
        list_response = auth_client.get("/agentcc/api-keys/")
        ids = {item["id"] for item in list_response.json()["result"]}
        assert str(key.id) not in ids

    @patch("agentcc.views.api_key.auth_bridge")
    def test_sync_api_keys_calls_bridge_sync_keys(
        self, mock_bridge, auth_client, organization
    ):
        mock_bridge.sync_keys.return_value = 3

        response = auth_client.post("/agentcc/api-keys/sync/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == {"synced": 3}
        mock_bridge.sync_keys.assert_called_once()
        # Sync is scoped to the active-request organization.
        assert mock_bridge.sync_keys.call_args.kwargs["org"].id == organization.id

    def test_sync_api_keys_unauthenticated(self, api_client):
        response = api_client.post("/agentcc/api-keys/sync/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_api_keys_cross_tenant_isolation(
        self, auth_client, api_client, organization, workspace, user
    ):
        from accounts.models.organization import Organization

        # Seed a key belonging to the current org and one to a foreign org.
        AgentccAPIKey.objects.create(
            gateway_key_id="gw-mine",
            name="mine",
            organization=organization,
            workspace=workspace,
        )
        foreign_org = Organization.objects.create(name="API Key Foreign Org")
        AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-not-mine",
            name="not-mine",
            organization=foreign_org,
            workspace=None,
        )

        response = auth_client.get("/agentcc/api-keys/")
        assert response.status_code == status.HTTP_200_OK
        ids = {row["gateway_key_id"] for row in response.json()["result"]}
        assert "gw-mine" in ids
        assert "gw-not-mine" not in ids

    @patch("agentcc.views.api_key.auth_bridge")
    def test_put_api_key_cross_tenant_returns_404(
        self, mock_bridge, auth_client, user, organization
    ):
        from accounts.models.organization import Organization

        foreign_org = Organization.objects.create(name="PUT Foreign Org")
        foreign_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-foreign",
            name="foreign",
            organization=foreign_org,
            workspace=None,
        )

        response = auth_client.put(
            f"/agentcc/api-keys/{foreign_key.id}/",
            {"name": "hijacked"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_bridge.update_key.assert_not_called()

    def test_patch_api_key_updates_name(self, auth_client, organization, workspace):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-patch",
            name="before",
            organization=organization,
            workspace=workspace,
        )
        with patch("agentcc.views.api_key.auth_bridge") as mock_bridge:

            def _update(api_key, **kwargs):
                for k, v in kwargs.items():
                    setattr(api_key, k, v)
                api_key.save(update_fields=[*kwargs.keys(), "updated_at"])
                return api_key

            mock_bridge.update_key.side_effect = _update
            response = auth_client.patch(
                f"/agentcc/api-keys/{key.id}/",
                {"name": "after"},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        key.refresh_from_db()
        assert key.name == "after"

    def test_revoke_api_key_idempotence(
        self, auth_client, organization, workspace, user, gateway
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-revoke-twice",
            name="revoke-twice",
            status=AgentccAPIKey.REVOKED,
            organization=organization,
            workspace=workspace,
        )
        # Spy on the audited service used by the resolved route, while allowing
        # its real idempotence branch to run outside pytest's atomic wrapper.
        view_class = resolve(f"/agentcc/api-keys/{key.pk}/revoke/").func.cls
        view_globals = view_class.revoke.__globals__
        revoke_with_audit = MagicMock(wraps=view_globals["revoke_key_with_audit"])
        with patch.dict(view_globals, revoke_key_with_audit=revoke_with_audit):
            response = auth_client.post(f"/agentcc/api-keys/{key.id}/revoke/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        revoke_with_audit.assert_called_once_with(key, user)
        assert response.json()["result"]["status"] == AgentccAPIKey.REVOKED
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.REVOKED
        gateway.revoke_key_confirmed.assert_not_called()
        gateway.revoke_key.assert_not_called()
        assert (
            not AuditLog.no_workspace_objects.using(key._state.db)
            .filter(target_id=key.pk, action=AuditAction.GATEWAY_KEY_REVOKED)
            .exists()
        )


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyDelete:
    """DELETE /agentcc/api-keys/{id}/ revokes the key on the gateway, so it
    stops working now rather than at the gateway's next key sync."""

    @staticmethod
    def _key(organization, workspace, gateway_key_id="gw-delete"):
        return AgentccAPIKey.objects.create(
            gateway_key_id=gateway_key_id,
            name="delete-me",
            organization=organization,
            workspace=workspace,
            key_hash="7" * 64,
            key_prefix="sk-agentcc-7...",
            metadata={"org_id": str(organization.id)},
        )

    @staticmethod
    def _row(key):
        # Unfiltered: the default managers hide deleted rows.
        return AgentccAPIKey._base_manager.get(id=key.id)

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_delete_revokes_the_key_on_the_gateway(
        self, mock_get_client, auth_client, organization, workspace
    ):
        key = self._key(organization, workspace)
        seen = {}

        def _revoke(gateway_key_id):
            row = self._row(key)
            seen.update(id=gateway_key_id, status=row.status, deleted=row.deleted)
            return {"status": "revoked"}

        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = _revoke
        mock_get_client.return_value = mock_client

        response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        # Revoked here before the gateway call, so no key sync can hand it back.
        assert seen == {"id": "gw-delete", "status": "revoked", "deleted": False}
        row = self._row(key)
        assert row.deleted and row.status == AgentccAPIKey.REVOKED
        assert not auth_bridge.gateway_loadable_keys().filter(id=key.id).exists()

    @pytest.mark.parametrize(
        "error",
        [
            GatewayClientError("Cannot connect to gateway at http://gw: refused"),
            GatewayClientError("Gateway request timed out: read"),
            GatewayClientError("Gateway returned 500: boom", status_code=500),
            GatewayClientError("Gateway returned 401: unauthorized", status_code=401),
        ],
        ids=["unreachable", "timeout", "server-error", "bad-admin-token"],
    )
    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_delete_fails_loudly_when_the_gateway_cannot_revoke(
        self, mock_get_client, auth_client, organization, workspace, error
    ):
        key = self._key(organization, workspace)
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = error
        mock_get_client.return_value = mock_client

        response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["result"] == get_error_message(
            "AGENTCC_KEY_DELETE_GATEWAY_UNREACHABLE"
        )
        # Not deleted, so the caller can retry; revoked, so the gateway's next
        # key pull leaves it out and sync_keys revokes it there.
        row = self._row(key)
        assert not row.deleted and row.status == AgentccAPIKey.REVOKED
        assert not auth_bridge.gateway_loadable_keys().filter(id=key.id).exists()
        listed = auth_client.get("/agentcc/api-keys/").json()["result"]
        assert [k["status"] for k in listed if k["id"] == str(key.id)] == ["revoked"]

        # Once the gateway answers, deleting again revokes there and deletes.
        mock_client.revoke_key.side_effect = None
        mock_client.revoke_key.return_value = {"status": "revoked"}
        response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert mock_client.revoke_key.call_count == 2
        assert self._row(key).deleted

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_delete_of_a_key_the_gateway_does_not_hold(
        self, mock_get_client, auth_client, organization, workspace
    ):
        key = self._key(organization, workspace)
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError(
            "Gateway returned 404: key_not_found", status_code=404
        )
        mock_get_client.return_value = mock_client

        response = auth_client.delete(f"/agentcc/api-keys/{key.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert self._row(key).deleted

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_delete_of_another_orgs_key_is_404_and_revokes_nothing(
        self, mock_get_client, auth_client
    ):
        foreign_org = Organization.objects.create(name="Delete Foreign Org")
        foreign = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-foreign-delete",
            name="foreign",
            organization=foreign_org,
            workspace=None,
        )
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        response = auth_client.delete(f"/agentcc/api-keys/{foreign.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_client.revoke_key.assert_not_called()
        row = self._row(foreign)
        assert not row.deleted and row.status == AgentccAPIKey.ACTIVE


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyBulkAPI:
    """Tests for the gateway startup /agentcc/api-keys/bulk/ endpoint."""

    def _admin_client(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {AGENTCC_TEST_ADMIN_TOKEN}")
        return client

    def test_bulk_api_keys_requires_admin_token(self, db):
        client = APIClient()
        with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", AGENTCC_TEST_ADMIN_TOKEN):
            assert client.get("/agentcc/api-keys/bulk/").status_code == (
                status.HTTP_403_FORBIDDEN
            )

            client.credentials(HTTP_AUTHORIZATION="Bearer wrong-token")
            assert client.get("/agentcc/api-keys/bulk/").status_code == (
                status.HTTP_403_FORBIDDEN
            )

    def test_bulk_api_keys_returns_gateway_safe_metadata(
        self,
        organization,
        workspace,
        user,
    ):
        # Only a live person's key is loadable.
        active = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-bulk-active",
            user=user,
            key_prefix="pk-bulk",
            key_hash="a" * 64,
            name="bulk-active",
            owner="platform",
            organization=organization,
            workspace=workspace,
            status=AgentccAPIKey.ACTIVE,
            allowed_models=["gpt-4o"],
            allowed_providers=["openai"],
            metadata={
                "source": "api-test",
                "enabled": True,
                "limits": {"rpm": 10},
                "tags": ["startup", "sync"],
                "none": None,
            },
        )
        no_hash = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-bulk-no-hash",
            name="bulk-no-hash",
            organization=organization,
            workspace=workspace,
            status=AgentccAPIKey.ACTIVE,
            key_hash="",
        )
        revoked = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-bulk-revoked",
            name="bulk-revoked",
            organization=organization,
            workspace=workspace,
            status=AgentccAPIKey.REVOKED,
            key_hash="b" * 64,
        )
        deleted = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-bulk-deleted",
            name="bulk-deleted",
            organization=organization,
            workspace=workspace,
            status=AgentccAPIKey.ACTIVE,
            key_hash="c" * 64,
            deleted=True,
        )

        with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", AGENTCC_TEST_ADMIN_TOKEN):
            response = self._admin_client().get("/agentcc/api-keys/bulk/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        rows = response.json()["result"]
        returned_ids = {row["id"] for row in rows}
        assert active.gateway_key_id in returned_ids
        assert no_hash.gateway_key_id not in returned_ids
        assert revoked.gateway_key_id not in returned_ids
        assert deleted.gateway_key_id not in returned_ids

        row = next(row for row in rows if row["id"] == active.gateway_key_id)
        assert row["key_hash"] == "a" * 64
        assert row["models"] == ["gpt-4o"]
        assert row["providers"] == ["openai"]
        assert row["metadata"] == {
            "source": "api-test",
            "enabled": "true",
            "limits": '{"rpm":10}',
            "tags": '["startup","sync"]',
            "org_id": str(organization.id),
            "user_id": str(user.id),
        }


# Named one by one, so a name dropped from the validators' list fails here.
RESERVED_KEY_METADATA = [
    "org_id",
    "type",
    "key_type",
    "access_groups",
    "allow_policy_override",
    "role",
    "team",
    "id",
    "name",
    "owner",
    "mcp_personal",
    "scopes",
    "budget_limit_usd",
    "budget_period",
    "is_admin",
    "internal_service",
]


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyReservedMetadata:
    """A tenant cannot set the key metadata the gateway reads as authority."""

    @pytest.fixture
    def auth_client(self, user, organization, workspace):
        from agentcc.tests.test_personal_key_self_service import session_client

        return session_client(user, organization, workspace)

    @pytest.mark.parametrize("reserved", RESERVED_KEY_METADATA)
    @patch("agentcc.views.api_key.auth_bridge")
    def test_create_rejects_reserved_metadata(
        self, mock_bridge, session_auth_client, reserved
    ):
        auth_client = session_auth_client
        mock_bridge.provision_key.side_effect = AssertionError("reached the bridge")

        response = auth_client.post(
            "/agentcc/api-keys/",
            {"name": "reserved-key", "metadata": {reserved: "x", "env": "prod"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = str(response.json()["result"])
        assert message.endswith(f"cannot be set on an API key: {reserved}."), message
        mock_bridge.provision_key.assert_not_called()

    @pytest.mark.parametrize("reserved", RESERVED_KEY_METADATA)
    @patch("agentcc.views.api_key.auth_bridge")
    def test_update_rejects_reserved_metadata(
        self, mock_bridge, auth_client, organization, workspace, reserved
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id=f"gw-reserved-{reserved}",
            name="reserved",
            organization=organization,
            workspace=workspace,
            metadata={"env": "prod"},
        )
        mock_bridge.update_key.side_effect = AssertionError("reached the bridge")

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {reserved: "x"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = str(response.json()["result"])
        assert message.endswith(f"cannot be set on an API key: {reserved}."), message
        mock_bridge.update_key.assert_not_called()
        key.refresh_from_db()
        assert key.metadata == {"env": "prod"}

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_a_tenant_cannot_rebind_its_key_to_another_org(
        self, mock_get_client, auth_client, organization, workspace
    ):
        other_org = Organization.objects.create(name="Rebind Victim Org")
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-rebind",
            name="rebind",
            organization=organization,
            workspace=workspace,
            key_hash="6" * 64,
            metadata={"org_id": str(organization.id)},
        )
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"org_id": str(other_org.id)}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = str(response.json()["result"])
        assert "reserved" in message and "org_id" in message, message
        mock_client.update_key.assert_not_called()
        key.refresh_from_db()
        assert key.metadata == {"org_id": str(organization.id)}

        # Labels still go through, and the gateway gets the key's own org.
        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"env": "prod", "service": "infra"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        sent = mock_client.update_key.call_args.kwargs["metadata"]
        assert sent == {
            "env": "prod",
            "service": "infra",
            "org_id": str(organization.id),
        }

    def test_a_client_can_write_back_the_metadata_it_read(
        self, session_auth_client, organization, gateway
    ):
        """Responses carry the key's org_id, so read, edit a label, write back."""
        auth_client = session_auth_client
        created = auth_client.post(
            "/agentcc/api-keys/",
            {"name": "roundtrip", "metadata": {"env": "dev"}},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        gateway.import_committed_key.assert_called_once()
        key_id = created.json()["result"]["id"]

        read = auth_client.get(f"/agentcc/api-keys/{key_id}/")
        assert read.status_code == status.HTTP_200_OK, read.json()
        metadata = read.json()["result"]["metadata"]
        assert metadata == {"env": "dev", "org_id": str(organization.id)}
        metadata["env"] = "prod"
        response = auth_client.patch(
            f"/agentcc/api-keys/{key_id}/", {"metadata": metadata}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        gateway.update_key.assert_called_once()
        sent = gateway.update_key.call_args.kwargs["metadata"]
        assert sent == {"env": "prod", "org_id": str(organization.id)}

    def test_create_accepts_the_org_id_of_the_org_it_is_created_in(
        self, session_auth_client, organization, user, gateway
    ):
        auth_client = session_auth_client

        response = auth_client.post(
            "/agentcc/api-keys/",
            {
                "name": "own-org-create",
                "metadata": {"org_id": str(organization.id), "env": "dev"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        gateway.import_committed_key.assert_called_once()
        sent = gateway.import_committed_key.call_args.args[0]["metadata"]
        # The key is the session person's, and the gateway is told so.
        assert sent == {
            "env": "dev",
            "org_id": str(organization.id),
            "user_id": str(user.id),
        }

    @patch("agentcc.views.api_key.auth_bridge")
    def test_the_keys_own_org_id_does_not_let_other_reserved_entries_through(
        self, mock_bridge, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-own-org-plus-type",
            name="own-org",
            organization=organization,
            workspace=workspace,
            metadata={"org_id": str(organization.id)},
        )
        mock_bridge.update_key.side_effect = AssertionError("reached the bridge")

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"metadata": {"org_id": str(organization.id), "type": "internal"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = str(response.json()["result"])
        assert message.endswith("cannot be set on an API key: type."), message
        mock_bridge.update_key.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestAgentccRequestLogAPI:
    """Tests for /agentcc/request-logs/ endpoints."""

    def test_list_request_logs_authenticated(self, auth_client):
        response = auth_client.get("/agentcc/request-logs/")
        assert response.status_code == status.HTTP_200_OK

    def test_list_request_logs_keeps_accepting_large_limits(self, auth_client):
        """Documenting the list query must not cap `limit`; limit=200 worked
        before the query serializer existed."""
        response = auth_client.get("/agentcc/request-logs/?limit=200")
        assert response.status_code == status.HTTP_200_OK

    def test_list_request_logs_still_rejects_non_positive_limit(self, auth_client):
        response = auth_client.get("/agentcc/request-logs/?limit=0")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_request_logs_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/request-logs/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_retrieve_request_log_unknown_id_returns_404(self, auth_client):
        # A random UUID that does not belong to any log row.
        import uuid

        response = auth_client.get(f"/agentcc/request-logs/{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_request_log_unauthenticated(self, api_client):
        import uuid

        response = api_client.get(f"/agentcc/request-logs/{uuid.uuid4()}/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_list_request_logs_with_data(
        self, auth_client, gateway_id, organization, workspace
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-100",
            model="gpt-4",
            provider="openai",
            status_code=200,
            latency_ms=120,
        )
        response = auth_client.get("/agentcc/request-logs/")
        assert response.status_code == status.HTTP_200_OK

    def test_filter_by_model(self, auth_client, gateway_id, organization, workspace):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-200",
            model="claude-3",
            provider="anthropic",
            status_code=200,
        )
        response = auth_client.get("/agentcc/request-logs/?model=claude-3")
        assert response.status_code == status.HTTP_200_OK

    def test_filter_by_is_error(self, auth_client, gateway_id, organization, workspace):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-err",
            model="gpt-4",
            is_error=True,
            error_message="rate limited",
            status_code=429,
        )
        response = auth_client.get("/agentcc/request-logs/?is_error=true")
        assert response.status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.api
class TestWebhookAPI:
    """Tests for /agentcc/webhook/logs/ endpoint."""

    def test_webhook_ingests_logs(self, api_client, gateway_id, organization):
        # The webhook view now requires a shared secret header, and the
        # ingestion pipeline resolves the organization via either an
        # ``auth_key_id`` that maps to a ``AgentccAPIKey`` or ``metadata.org_id``.
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "test-secret"):
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": str(gateway_id),
                    "logs": [
                        {
                            "request_id": "wh-req-1",
                            "model": "gpt-4",
                            "provider": "openai",
                            "latency_ms": 200,
                            "input_tokens": 50,
                            "output_tokens": 100,
                            "total_tokens": 150,
                            "cost": 0.003,
                            "status_code": 200,
                            "metadata": {"org_id": str(organization.id)},
                        },
                        {
                            "request_id": "wh-req-2",
                            "model": "claude-3",
                            "provider": "anthropic",
                            "latency_ms": 300,
                            "status_code": 200,
                            "metadata": {"org_id": str(organization.id)},
                        },
                    ],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="test-secret",
            )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        assert data["result"]["ingested"] == 2

        # Verify logs were created in DB
        assert AgentccRequestLog.no_workspace_objects.filter(
            request_id="wh-req-1"
        ).exists()
        assert AgentccRequestLog.no_workspace_objects.filter(
            request_id="wh-req-2"
        ).exists()

    def test_webhook_missing_gateway_id(self, api_client):
        # No ``AGENTCC_WEBHOOK_SECRET`` configured → always 503 (not configured).
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", ""):
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {"logs": []},
                format="json",
            )
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_webhook_invalid_gateway_id(self, api_client, db):
        # Current webhook view ignores ``gateway_id``; an unknown one still
        # reaches ingestion path. Without a shared secret it returns 503.
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", ""):
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": "00000000-0000-0000-0000-000000000099",
                    "logs": [],
                },
                format="json",
            )
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_webhook_empty_logs(self, api_client, gateway_id):
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "test-secret"):
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": str(gateway_id),
                    "logs": [],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="test-secret",
            )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["ingested"] == 0

    def test_webhook_rejects_unknown_body_field(self, api_client):
        # The credentials are checked first; a malformed batch from the
        # gateway is 400 invalid_log_batch, the one refusal it does not retry.
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "test-secret"):
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {"logs": [], "legacy_extra": True},
                format="json",
                HTTP_X_WEBHOOK_SECRET="test-secret",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "invalid_log_batch"
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_shadow_webhook_rejects_unknown_body_field(self, api_client):
        response = api_client.post(
            "/agentcc/webhook/shadow-results/",
            {"results": [], "legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_webhook_with_secret(self, api_client, gateway_id):
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "my-secret"):
            # Without secret — should fail
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {"gateway_id": str(gateway_id), "logs": []},
                format="json",
            )
            assert response.status_code == status.HTTP_401_UNAUTHORIZED

            # With correct secret — should succeed
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {"gateway_id": str(gateway_id), "logs": []},
                format="json",
                HTTP_X_WEBHOOK_SECRET="my-secret",
            )
            assert response.status_code == status.HTTP_200_OK


# ──────────────────────────────────────────────────────────────
# Phase 5.2: Advanced Filters, Search, Sessions, Export
# ──────────────────────────────────────────────────────────────


@pytest.fixture
def sample_logs(organization, workspace):
    """Create a set of request logs for testing filters/search/sessions."""
    now = timezone.now()
    logs = []
    # Log 1: gpt-4, success, session A
    logs.append(
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-001",
            model="gpt-4",
            provider="openai",
            status_code=200,
            latency_ms=500,
            cost=Decimal("0.003000"),
            input_tokens=100,
            output_tokens=200,
            total_tokens=300,
            is_error=False,
            cache_hit=False,
            session_id="sess-A",
            user_id="user-1",
            started_at=now,
            request_body={"messages": [{"role": "user", "content": "hello"}]},
            response_body={"choices": [{"message": {"content": "hi"}}]},
        )
    )
    # Log 2: claude-3, error, session A
    logs.append(
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-002",
            model="claude-3",
            provider="anthropic",
            status_code=429,
            latency_ms=50,
            cost=Decimal("0.000000"),
            input_tokens=80,
            output_tokens=0,
            total_tokens=80,
            is_error=True,
            error_message="rate limited",
            cache_hit=False,
            session_id="sess-A",
            user_id="user-1",
            started_at=now,
        )
    )
    # Log 3: gpt-4, success, cache hit, session B
    logs.append(
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-003",
            model="gpt-4",
            provider="openai",
            status_code=200,
            latency_ms=10,
            cost=Decimal("0.000100"),
            input_tokens=50,
            output_tokens=100,
            total_tokens=150,
            is_error=False,
            cache_hit=True,
            session_id="sess-B",
            user_id="user-2",
            guardrail_triggered=True,
            started_at=now,
        )
    )
    # Log 4: gpt-4, success, no session
    logs.append(
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-004",
            model="gpt-4",
            provider="openai",
            status_code=200,
            latency_ms=1200,
            cost=Decimal("0.010000"),
            input_tokens=500,
            output_tokens=800,
            total_tokens=1300,
            is_error=False,
            cache_hit=False,
            session_id="",
            user_id="user-1",
            started_at=now,
        )
    )
    return logs


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogAdvancedFilters:
    """Tests for Phase 5.2 advanced filter query params."""

    def test_filter_by_multi_model(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?model=gpt-4,claude-3")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 4  # all logs match

    def test_filter_by_single_provider(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?provider=anthropic")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1  # only claude-3 log

    def test_filter_by_cache_hit(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?cache_hit=true")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1  # req-003

    def test_filter_by_guardrail_triggered(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?guardrail_triggered=true")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1

    def test_filter_by_latency_range(self, auth_client, sample_logs):
        response = auth_client.get(
            "/agentcc/request-logs/?min_latency=100&max_latency=600"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1  # req-001 (500ms)

    def test_filter_by_cost_range(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?min_cost=0.005")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1  # req-004 (0.010)

    def test_filter_by_user_id(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?user_id=user-2")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1

    def test_filter_by_session_id(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?session_id=sess-A")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2

    def test_filter_by_status_code_single(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?status_code=429")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1

    @pytest.mark.parametrize(
        "value",
        [
            "5xx",
            "429,5xx",
            "99",
            "600",
            "429,,500",
            "",
            "4290",
            "429abc",
            "200;DROP",
            "200 OR 1=1",
            "429,",
        ],
    )
    def test_invalid_status_code_list(self, auth_client: APIClient, value: str) -> None:
        response = auth_client.get("/agentcc/request-logs/", {"status_code": value})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "status_code" in response.json()["details"]

    @pytest.mark.parametrize("value", ["429,500", " 429 , 500 "])
    def test_filter_by_status_code_multi(
        self, auth_client, organization, workspace, value
    ):
        for code in (200, 429, 500):
            AgentccRequestLog.objects.create(
                organization=organization, workspace=workspace, status_code=code
            )
        response = auth_client.get("/agentcc/request-logs/", {"status_code": value})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert sorted(row["status_code"] for row in results) == [429, 500]

    @pytest.mark.parametrize(
        "path", ["search/", "sessions/", "sessions/sess-A/", "export/", "{log_id}/"]
    )
    def test_invalid_status_code_on_filtered_actions(
        self, auth_client: APIClient, sample_logs: list[AgentccRequestLog], path: str
    ) -> None:
        path = path.format(log_id=sample_logs[0].pk)
        response = auth_client.get(
            f"/agentcc/request-logs/{path}", {"status_code": "429,5xx", "q": "req-"}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"] == {
            "status_code": ["Enter comma-separated HTTP status codes from 100 to 599."]
        }
        assert b"429,5xx" not in response.content

    @pytest.mark.parametrize(
        ("action", "path", "params"),
        [
            ("search", "search/", {"q": "req-", "ordering": "-latency_ms"}),
            (
                "sessions",
                "sessions/",
                {"user_id": "user-1", "ordering": "-request_count"},
            ),
            ("session_detail", "sessions/sess-A/", {"ordering": "-started_at"}),
            ("export", "export/", {"export_format": "json", "ordering": "-started_at"}),
            ("retrieve", "{log_id}/", {"request_id": "req-002"}),
        ],
    )
    def test_status_code_preserves_action_query_params(
        self,
        auth_client: APIClient,
        sample_logs: list[AgentccRequestLog],
        action: str,
        path: str,
        params: dict[str, str],
    ) -> None:
        path = path.format(log_id=sample_logs[1].pk)
        query = {"status_code": "429,500", **params}
        response = auth_client.get(f"/agentcc/request-logs/{path}", query)
        assert response.status_code == status.HTTP_200_OK

        # DRF can accept extra keys that a client generated from the schema rejects.
        view_action = getattr(AgentccRequestLogViewSet, action)
        schema = getattr(view_action, "_swagger_auto_schema", {})
        query_serializer = schema.get("get", schema).get("query_serializer")
        if query_serializer is not None:
            assert query.keys() <= query_serializer().fields.keys()

    @pytest.mark.parametrize(
        ("action", "path", "params"),
        [
            ("search", "search/", {"q": "req-"}),
            ("sessions", "sessions/", {"user_id": "user-1"}),
            ("session_detail", "sessions/sess-A/", {}),
            ("export", "export/", {"export_format": "json"}),
            ("retrieve", "{log_id}/", {}),
        ],
    )
    def test_status_code_filter_excludes_other_statuses(
        self,
        auth_client: APIClient,
        sample_logs: list[AgentccRequestLog],
        action: str,
        path: str,
        params: dict[str, str],
    ) -> None:
        query = {"status_code": "429,500", **params}
        if action == "retrieve":
            # The 200-coded log is outside the filter, so it is not found.
            url = f"/agentcc/request-logs/{path.format(log_id=sample_logs[0].pk)}"
            response = auth_client.get(url, query)
            assert response.status_code == status.HTTP_404_NOT_FOUND
            return
        response = auth_client.get(f"/agentcc/request-logs/{path}", query)
        assert response.status_code == status.HTTP_200_OK
        if response.streaming:
            body = b"".join(response.streaming_content)
        else:
            body = response.content
        assert b"req-001" not in body and b"req-003" not in body
        if action == "sessions":
            sessions = _find_dicts(response.json(), "session_id")
            counts = {row["session_id"]: row["request_count"] for row in sessions}
            assert counts.get("sess-A") == 1
        else:
            assert b"req-002" in body

    def test_filter_by_status_code_range(self, auth_client, sample_logs):
        response = auth_client.get(
            "/agentcc/request-logs/?min_status_code=400&max_status_code=499"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["status_code"] == 429

    def test_ordering_by_latency(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/?ordering=-latency_ms")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        results = data["results"]
        assert results[0]["latency_ms"] >= results[-1]["latency_ms"]

    def test_filter_composition(self, auth_client, sample_logs):
        """Multiple filters compose with AND."""
        response = auth_client.get(
            "/agentcc/request-logs/?model=gpt-4&is_error=false&cache_hit=false"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # req-001 and req-004 match
        assert data["count"] == 2


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogDetailView:
    """Tests for Phase 5.2 detail view with body fields."""

    def test_retrieve_includes_bodies(self, auth_client, sample_logs):
        log = sample_logs[0]  # req-001 has request_body and response_body
        response = auth_client.get(f"/agentcc/request-logs/{log.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "request_body" in data["result"]
        assert data["result"]["request_body"]["messages"][0]["content"] == "hello"
        assert "response_body" in data["result"]

    def test_list_excludes_bodies(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # List serializer should NOT include body fields
        first_result = data["results"][0]
        assert "request_body" not in first_result
        assert "response_body" not in first_result


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogSearch:
    """Tests for Phase 5.2 search endpoint."""

    def test_search_by_model_name(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/search/?q=claude")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1

    def test_search_by_error_message(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/search/?q=rate+limited")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] >= 1

    def test_search_by_request_id(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/search/?q=req-003")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1

    def test_search_too_short(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/search/?q=a")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_search_empty(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/search/?q=")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogSessions:
    """Tests for Phase 5.2 session aggregation endpoints."""

    def test_sessions_list(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/sessions/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # 2 sessions: sess-A (2 logs), sess-B (1 log)
        assert data["count"] == 2

    def test_sessions_aggregation(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/sessions/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        sessions = {s["session_id"]: s for s in data["results"]}

        sess_a = sessions["sess-A"]
        assert sess_a["request_count"] == 2
        assert sess_a["error_count"] == 1
        assert "gpt-4" in sess_a["models"]
        assert "claude-3" in sess_a["models"]

        sess_b = sessions["sess-B"]
        assert sess_b["request_count"] == 1
        assert sess_b["error_count"] == 0

    def test_sessions_ordering_by_request_count(self, auth_client, sample_logs):
        response = auth_client.get(
            "/agentcc/request-logs/sessions/?ordering=-request_count"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["results"][0]["session_id"] == "sess-A"
        assert data["results"][0]["request_count"] == 2

    def test_sessions_apply_log_filters_before_aggregation(
        self, auth_client, sample_logs
    ):
        response = auth_client.get("/agentcc/request-logs/sessions/?provider=anthropic")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["session_id"] == "sess-A"
        assert data["results"][0]["request_count"] == 1
        assert data["results"][0]["providers"] == ["anthropic"]

    def test_session_detail(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/sessions/sess-A/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2

    def test_session_detail_not_found(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/sessions/nonexistent/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_sessions_excludes_empty_session_id(self, auth_client, sample_logs):
        """Logs with empty session_id should not appear in sessions."""
        response = auth_client.get("/agentcc/request-logs/sessions/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        session_ids = [s["session_id"] for s in data["results"]]
        assert "" not in session_ids


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogExport:
    """Tests for Phase 5.2 export endpoint."""

    def test_export_csv(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/export/?export_format=csv")
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == "text/csv"
        assert "attachment" in response["Content-Disposition"]
        content = b"".join(response.streaming_content).decode()
        lines = content.strip().split("\n")
        assert len(lines) == 5  # header + 4 data rows

    def test_export_json(self, auth_client, sample_logs):
        response = auth_client.get("/agentcc/request-logs/export/?export_format=json")
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == "application/json"
        assert response["Content-Disposition"] == (
            'attachment; filename="agentcc-logs.json"'
        )
        content = b"".join(response.streaming_content).decode()
        rows = json.loads(content)
        assert isinstance(rows, list)
        assert len(rows) == 4
        assert {row["request_id"] for row in rows} == {
            log.request_id for log in sample_logs
        }

    def test_export_with_filters(self, auth_client, sample_logs):
        response = auth_client.get(
            "/agentcc/request-logs/export/?export_format=csv&model=claude-3",
        )
        assert response.status_code == status.HTTP_200_OK
        content = b"".join(response.streaming_content).decode()
        lines = content.strip().split("\n")
        assert len(lines) == 2  # header + 1 data row

    def test_export_with_search_param(self, auth_client, sample_logs):
        response = auth_client.get(
            "/agentcc/request-logs/export/?export_format=csv&search=req-003",
        )
        assert response.status_code == status.HTTP_200_OK
        content = b"".join(response.streaming_content).decode()
        lines = content.strip().split("\n")
        assert len(lines) == 2  # header + 1 data row
        assert "req-003" in lines[1]
        assert "req-001" not in content

    def test_export_empty(self, auth_client, sample_logs):
        response = auth_client.get(
            "/agentcc/request-logs/export/?model=nonexistent-model"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_export_default_csv(self, auth_client, sample_logs):
        """Default format should be CSV."""
        response = auth_client.get("/agentcc/request-logs/export/")
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == "text/csv"


@pytest.fixture
def tagged_logs(organization, workspace):
    """Request logs tagged with application, service and custom metadata.

    Two more logs belong to another organization and must never surface.
    """
    now = timezone.now()
    own = [
        # request_id, model, provider, status, error, session, metadata
        (
            "tag-001",
            "gpt-4",
            "openai",
            500,
            "checkout upstream timeout",
            "sess-checkout",
            {
                "application": "checkout",
                "service": "recommendations",
                "team": "growth",
                "env": "prod",
            },
        ),
        (
            "tag-002",
            "gpt-4",
            "openai",
            200,
            "",
            "sess-checkout",
            {"application": "checkout", "service": "fraud-check", "team": "growth"},
        ),
        (
            "tag-003",
            "claude-3",
            "anthropic",
            429,
            "search rate limited",
            "sess-search",
            {"application": "search", "service": "answer", "team": "core"},
        ),
        ("tag-004", "gpt-4", "openai", 200, "", "sess-untagged", {}),
    ]
    logs = [
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id=request_id,
            model=model,
            provider=provider,
            status_code=status_code,
            is_error=status_code >= 400,
            error_message=error_message,
            latency_ms=100,
            cost=Decimal("0.001000"),
            total_tokens=100,
            session_id=session_id,
            started_at=now,
            metadata=metadata,
        )
        for request_id, model, provider, status_code, error_message, session_id, metadata in own
    ]

    foreign_org = Organization.objects.create(name="Tagged Logs Foreign Org")
    for request_id, metadata in [
        (
            "tag-foreign-001",
            {"application": "checkout", "service": "recommendations", "team": "growth"},
        ),
        (
            "tag-foreign-002",
            {
                "application": "foreign-app",
                "service": "foreign-svc",
                "team": "foreign-team",
            },
        ),
    ]:
        AgentccRequestLog.no_workspace_objects.create(
            organization=foreign_org,
            workspace=None,
            request_id=request_id,
            model="gpt-4",
            provider="openai",
            status_code=500,
            is_error=True,
            error_message="foreign failure",
            session_id="sess-foreign",
            started_at=now,
            metadata=metadata,
        )
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=foreign_org, name="team"
    )
    return logs


def _request_ids(response):
    return {row["request_id"] for row in response.json()["results"]}


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogTagFilters:
    """Tests for filtering request logs by application, service and custom tags."""

    def test_filter_by_application(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?application=checkout")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2
        assert _request_ids(response) == {"tag-001", "tag-002"}
        assert {row["metadata"]["application"] for row in data["results"]} == {
            "checkout"
        }

    def test_filter_by_multiple_applications_matches_any(
        self, auth_client, tagged_logs
    ):
        response = auth_client.get("/agentcc/request-logs/?application=checkout,search")
        assert response.status_code == status.HTTP_200_OK
        assert _request_ids(response) == {"tag-001", "tag-002", "tag-003"}

    def test_filter_by_service(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?service=answer")
        assert response.status_code == status.HTTP_200_OK
        assert _request_ids(response) == {"tag-003"}

    def test_filter_by_tag(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?tags=team:growth")
        assert response.status_code == status.HTTP_200_OK
        assert _request_ids(response) == {"tag-001", "tag-002"}

    def test_filter_by_same_tag_key_matches_any(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?tags=team:growth,team:core")
        assert response.status_code == status.HTTP_200_OK
        assert _request_ids(response) == {"tag-001", "tag-002", "tag-003"}

    def test_filter_by_multiple_tags_requires_all(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?tags=team:growth,env:prod")
        assert response.status_code == status.HTTP_200_OK
        assert _request_ids(response) == {"tag-001"}

    def test_filter_by_unknown_application_returns_nothing(
        self, auth_client, tagged_logs
    ):
        response = auth_client.get("/agentcc/request-logs/?application=nope")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 0

    def test_tag_without_key_value_is_rejected(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?tags=team")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_other_org_logs_never_match(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/?application=foreign-app")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 0

    def test_sessions_apply_tag_filters(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/sessions/?application=search")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["session_id"] == "sess-search"
        assert data["results"][0]["request_count"] == 1

    def test_search_applies_tag_filters(self, auth_client, tagged_logs):
        response = auth_client.get(
            "/agentcc/request-logs/search/?q=gpt&application=checkout"
        )
        assert response.status_code == status.HTTP_200_OK
        assert _request_ids(response) == {"tag-001", "tag-002"}

    def test_export_applies_tag_filters(self, auth_client, tagged_logs):
        response = auth_client.get(
            "/agentcc/request-logs/export/?export_format=csv&application=search"
        )
        assert response.status_code == status.HTTP_200_OK
        content = b"".join(response.streaming_content).decode()
        lines = content.strip().split("\n")
        assert len(lines) == 2  # header + 1 data row
        assert "tag-003" in lines[1]
        assert "tag-001" not in content


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogMetadataValues:
    """Tests for GET /agentcc/request-logs/metadata-values/"""

    def test_returns_distinct_application_and_service_values(
        self, auth_client, tagged_logs
    ):
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["application"] == ["checkout", "search"]
        assert result["service"] == ["answer", "fraud-check", "recommendations"]

    def test_provider_and_model_values_are_distinct_and_workspace_scoped(
        self, auth_client, organization, user, tagged_logs
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other request log workspace",
            organization=organization,
            created_by=user,
        )
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            provider="other-provider",
            model="other-model",
            started_at=timezone.now(),
        )
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["provider"] == ["anthropic", "openai"]
        assert result["model"] == ["claude-3", "gpt-4"]

    @patch("agentcc.services.request_log_metadata.METADATA_VALUES_SAMPLE_SIZE", 2)
    @patch("agentcc.services.request_log_metadata.METADATA_VALUES_LIMIT", 1)
    def test_provider_and_model_are_capped_per_field_from_recent_requests(
        self, auth_client, organization, workspace
    ):
        now = timezone.now()
        newest_first = [
            ("provider-b", "model-c"),
            ("provider-c", "model-b"),
            ("provider-a", "model-a"),
        ]
        for age, (provider, model) in enumerate(newest_first):
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                started_at=now - timedelta(minutes=age),
                provider=provider,
                model=model,
            )
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["provider"] == ["provider-b"]
        assert result["model"] == ["model-b"]

    def test_tags_only_cover_declared_custom_properties(
        self, auth_client, organization, tagged_logs
    ):
        AgentccCustomPropertySchema.objects.create(
            organization=organization, name="team"
        )
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["tags"] == ["team:core", "team:growth"]

    def test_tags_empty_without_custom_properties(self, auth_client, tagged_logs):
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["tags"] == []

    @pytest.mark.parametrize(
        "value", ["", "billing,payments", "padded ", " padded", "   "]
    )
    def test_empty_values_and_values_with_a_comma_are_not_offered(
        self, auth_client, organization, workspace, tagged_logs, value
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            started_at=timezone.now(),
            provider=value,
            model=value,
            metadata={"application": value},
        )
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["application"] == ["checkout", "search"]
        assert value not in result["provider"]
        assert value not in result["model"]

    def test_other_org_values_are_excluded(
        self, auth_client, organization, tagged_logs
    ):
        AgentccCustomPropertySchema.objects.create(
            organization=organization, name="team"
        )
        response = auth_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "foreign-app" not in result["application"]
        assert "foreign-svc" not in result["service"]
        assert "team:foreign-team" not in result["tags"]

    def test_metadata_values_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/request-logs/metadata-values/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestWebhookWithBodies:
    """Tests for webhook ingestion of new Phase 5.2 body fields."""

    def test_webhook_ingests_bodies(self, api_client, gateway_id, organization):
        with patch("agentcc.views.webhook.AGENTCC_WEBHOOK_SECRET", "test-secret"):
            response = api_client.post(
                "/agentcc/webhook/logs/",
                {
                    "gateway_id": str(gateway_id),
                    "logs": [
                        {
                            "request_id": "body-req-1",
                            "model": "gpt-4",
                            "provider": "openai",
                            "status_code": 200,
                            "latency_ms": 100,
                            "request_body": {
                                "messages": [{"role": "user", "content": "test"}]
                            },
                            "response_body": {
                                "choices": [{"message": {"content": "response"}}]
                            },
                            "request_headers": {
                                "Authorization": "Bearer sk-secret",
                                "Content-Type": "application/json",
                            },
                            "response_headers": {"x-request-id": "abc"},
                            "guardrail_results": [
                                {"name": "pii", "action": "pass", "confidence": 0.98}
                            ],
                            "metadata": {"org_id": str(organization.id)},
                        },
                    ],
                },
                format="json",
                HTTP_X_WEBHOOK_SECRET="test-secret",
            )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["ingested"] == 1

        log = AgentccRequestLog.no_workspace_objects.get(request_id="body-req-1")
        assert log.request_body is not None
        assert log.response_body is not None
        assert log.guardrail_results is not None
        assert len(log.guardrail_results) == 1

        # Check headers stored (keys may be transformed by CamelCase parser)
        headers = log.request_headers
        assert headers is not None
        # At least one header should be sanitized (auth-related)
        sanitized = {k.lower(): v for k, v in headers.items()}
        assert sanitized.get("authorization") == "***"

        assert log.response_headers is not None


# =====================================================================
# Phase 5.3: Analytics Dashboard Tests
# =====================================================================


@pytest.fixture
def analytics_logs(organization, workspace):
    """Create a diverse set of request logs for analytics testing.

    Creates 10 logs across 2 models, 2 providers, with varied costs,
    latencies, error states, and cache hits for robust analytics testing.
    """
    now = timezone.now()
    logs = []
    base_data = [
        # model, provider, status, latency, cost, tokens, is_error, cache_hit, user_id
        ("gpt-4", "openai", 200, 500, "0.003000", 300, False, False, "user-1"),
        ("gpt-4", "openai", 200, 800, "0.005000", 500, False, False, "user-1"),
        ("gpt-4", "openai", 200, 100, "0.000500", 150, False, True, "user-2"),
        ("gpt-4", "openai", 500, 2000, "0.000000", 0, True, False, "user-1"),
        ("claude-3", "anthropic", 200, 300, "0.004000", 400, False, False, "user-2"),
        ("claude-3", "anthropic", 200, 450, "0.006000", 600, False, False, "user-1"),
        ("claude-3", "anthropic", 429, 50, "0.000000", 0, True, False, "user-2"),
        ("claude-3", "anthropic", 200, 200, "0.001000", 100, False, True, "user-3"),
        ("gpt-4", "openai", 200, 600, "0.004000", 350, False, False, "user-3"),
        ("gpt-4", "openai", 200, 150, "0.001000", 200, False, False, "user-2"),
    ]
    for i, (model, provider, sc, lat, cost, tok, err, cache, uid) in enumerate(
        base_data
    ):
        logs.append(
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=f"analytics-req-{i:03d}",
                model=model,
                provider=provider,
                status_code=sc,
                latency_ms=lat,
                cost=Decimal(cost),
                input_tokens=tok // 2,
                output_tokens=tok // 2,
                total_tokens=tok,
                is_error=err,
                cache_hit=cache,
                user_id=uid,
                session_id=f"sess-{uid}",
                started_at=now,
                error_message=(
                    "server error"
                    if sc == 500
                    else ("rate limited" if sc == 429 else "")
                ),
                guardrail_triggered=(i == 2),
            )
        )
    return logs


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsOverview:
    """Tests for GET /agentcc/analytics/overview/"""

    def test_overview_returns_kpis(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/overview/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        result = data["result"]

        # Check all KPI fields present
        for field in [
            "total_requests",
            "total_tokens",
            "total_cost",
            "avg_latency_ms",
            "error_rate",
            "cache_hit_rate",
            "p95_latency_ms",
            "active_models",
        ]:
            assert field in result, f"Missing field: {field}"
            assert "value" in result[field]
            assert "trend" in result[field]

        # Verify values
        assert result["total_requests"]["value"] == 10
        assert result["active_models"]["value"] == 2
        assert result["error_rate"]["value"] == 20.0  # 2 errors / 10 total
        assert result["cache_hit_rate"]["value"] == 20.0  # 2 cache hits / 10 total

    def test_overview_empty_data(self, auth_client, gateway_id):
        response = auth_client.get("/agentcc/analytics/overview/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total_requests"]["value"] == 0
        assert result["error_rate"]["value"] == 0.0

    def test_overview_unauthenticated(self, api_client):
        response = api_client.get("/agentcc/analytics/overview/")
        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_overview_with_gateway_filter(
        self, auth_client, analytics_logs, gateway_id
    ):
        response = auth_client.get(
            f"/agentcc/analytics/overview/?gateway_id={gateway_id}"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["total_requests"]["value"] == 10

    def test_overview_active_models_excludes_denied_tool_calls(
        self, auth_client, organization, workspace
    ):
        now = timezone.now()
        current_at = now - timedelta(hours=1)
        previous_at = now - timedelta(hours=36)

        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="model-req-001",
            model="gpt-4o",
            provider="openai",
            status_code=200,
            latency_ms=120,
            is_error=False,
            started_at=current_at,
        )
        for i in range(2):
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=f"mcp_denied_{i}",
                model="",
                provider="mcp",
                status_code=0,
                latency_ms=3,
                is_error=True,
                error_code="tool_denied",
                error_source="gateway",
                error_category="denied",
                started_at=current_at,
                metadata={
                    "mcp_tool_call_id": f"evt_{i}",
                    "mcp_tool": "support-tools__lookup_order",
                    "mcp_server_id": "support-tools",
                    "denied_by": "policy",
                    "request_kind": "mcp_tool_call",
                },
            )
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="mcp_denied_prev",
            model="",
            provider="mcp",
            status_code=0,
            latency_ms=3,
            is_error=True,
            error_code="tool_denied",
            error_source="gateway",
            error_category="denied",
            started_at=previous_at,
            metadata={
                "mcp_tool_call_id": "evt_prev",
                "mcp_tool": "support-tools__lookup_order",
                "mcp_server_id": "support-tools",
                "denied_by": "policy",
                "request_kind": "mcp_tool_call",
            },
        )

        response = auth_client.get("/agentcc/analytics/overview/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total_requests"]["value"] == 3
        assert result["active_models"]["value"] == 1
        assert result["active_models"]["trend"] is None


# The gateway key id the proxy stamps on every request log. It is the value
# `AgentccRequestLog.api_key_id` (a CharField) holds and the value
# `AgentccAPIKey.gateway_key_id` is matched on during log ingestion, so it is
# what the dashboard has to filter by. It is not, and never was, a UUID.
GATEWAY_KEY_ID = "gw-key-7f3a"


@pytest.fixture
def keyed_logs(organization, workspace):
    """Two logs stamped with a gateway key id, one without."""
    now = timezone.now()
    created = []
    for request_id, key_id in (
        ("keyed-req-001", GATEWAY_KEY_ID),
        ("keyed-req-002", GATEWAY_KEY_ID),
        ("keyed-req-003", "gw-key-other"),
    ):
        created.append(
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=request_id,
                model="gpt-4",
                provider="openai",
                status_code=200,
                latency_ms=100,
                cost=Decimal("0.001000"),
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                is_error=False,
                api_key_id=key_id,
                started_at=now,
            )
        )
    return created


@pytest.mark.integration
@pytest.mark.api
class TestApiKeyIdFilter:
    """`api_key_id` filters on gateway key ids, which are not UUIDs."""

    def test_overview_accepts_gateway_key_id(self, auth_client, keyed_logs):
        response = auth_client.get(
            f"/agentcc/analytics/overview/?api_key_id={GATEWAY_KEY_ID}"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["total_requests"]["value"] == 2

    def test_overview_blank_api_key_id_is_no_filter(self, auth_client, keyed_logs):
        """An unset filter arrives as `api_key_id=`; that is not a failure."""
        response = auth_client.get("/agentcc/analytics/overview/?api_key_id=")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["total_requests"]["value"] == 3

    def test_overview_rejects_impossible_key_reference(self, auth_client):
        """Longer than the column can hold: a real bad reference still errors."""
        response = auth_client.get(
            "/agentcc/analytics/overview/?api_key_id=" + "x" * 256
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "api_key_id" in response.json()["result"]

    def test_request_logs_accept_gateway_key_id(self, auth_client, keyed_logs):
        response = auth_client.get(
            f"/agentcc/request-logs/?api_key_id={GATEWAY_KEY_ID}"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2
        assert {row["request_id"] for row in data["results"]} == {
            "keyed-req-001",
            "keyed-req-002",
        }

    def test_request_logs_blank_api_key_id_is_no_filter(self, auth_client, keyed_logs):
        response = auth_client.get("/agentcc/request-logs/?api_key_id=")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 3

    def test_request_logs_reject_impossible_key_reference(self, auth_client):
        response = auth_client.get("/agentcc/request-logs/?api_key_id=" + "x" * 256)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "api_key_id" in response.json()["result"]


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsUsageTimeseries:
    """Tests for GET /agentcc/analytics/usage-timeseries/"""

    def test_usage_ungrouped(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/usage-timeseries/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["granularity"] == "hour"
        assert "series" in result
        assert isinstance(result["series"], list)
        # At least one bucket with data
        data_buckets = [s for s in result["series"] if s["request_count"] > 0]
        assert len(data_buckets) >= 1
        # Sum of request counts should equal 10
        total = sum(s["request_count"] for s in result["series"])
        assert total == 10

    def test_usage_grouped_by_model(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?group_by=model"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["group_by"] == "model"
        assert "groups" in result
        assert "gpt-4" in result["groups"]
        assert "claude-3" in result["groups"]

    def test_usage_grouped_by_provider(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?group_by=provider"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "openai" in result["groups"]
        assert "anthropic" in result["groups"]

    def test_usage_with_granularity(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?granularity=day"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["granularity"] == "day"

    def test_usage_invalid_granularity_answers_400(self, auth_client, analytics_logs):
        # No longer silently bucketed by hour.
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?granularity=invalid"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "granularity" in str(response.json()).lower()


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsCostBreakdown:
    """Tests for GET /agentcc/analytics/cost-breakdown/"""

    def test_cost_by_model(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/cost-breakdown/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["group_by"] == "model"
        assert "total_cost" in result
        assert "breakdown" in result
        assert len(result["breakdown"]) == 2  # gpt-4 and claude-3

        # Verify breakdown has correct fields
        item = result["breakdown"][0]
        for field in [
            "name",
            "total_cost",
            "percentage",
            "request_count",
            "total_tokens",
            "avg_cost_per_request",
        ]:
            assert field in item, f"Missing field: {field}"

    def test_cost_by_provider(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/cost-breakdown/?group_by=provider"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["group_by"] == "provider"
        names = [b["name"] for b in result["breakdown"]]
        assert "openai" in names
        assert "anthropic" in names

    def test_cost_by_user(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/cost-breakdown/?group_by=user_id"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert len(result["breakdown"]) == 3  # user-1, user-2, user-3

    def test_cost_top_n(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/cost-breakdown/?top_n=1")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        # 1 top model + 1 "Other"
        assert len(result["breakdown"]) == 2
        assert result["breakdown"][1]["name"] == "Other"

    def test_cost_percentages_sum_to_100(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/cost-breakdown/")
        result = response.json()["result"]
        total_pct = sum(b["percentage"] for b in result["breakdown"])
        assert 99.0 <= total_pct <= 101.0  # allow rounding tolerance

    def test_cost_empty_data(self, auth_client, gateway_id):
        response = auth_client.get("/agentcc/analytics/cost-breakdown/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total_cost"] == "0"
        assert len(result["breakdown"]) == 0


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsLatencyStats:
    """Tests for GET /agentcc/analytics/latency-stats/"""

    def test_latency_returns_summary_and_timeseries(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/latency-stats/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "summary" in result
        assert "timeseries" in result

        summary = result["summary"]
        for field in [
            "avg_ms",
            "min_ms",
            "max_ms",
            "p50_ms",
            "p90_ms",
            "p95_ms",
            "p99_ms",
            "total_requests",
        ]:
            assert field in summary, f"Missing summary field: {field}"

        assert summary["total_requests"] == 10
        assert summary["min_ms"] == 50  # lowest latency in test data
        assert summary["max_ms"] == 2000  # highest latency in test data

    def test_latency_percentiles_ordering(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/latency-stats/")
        summary = response.json()["result"]["summary"]
        assert summary["p50_ms"] <= summary["p90_ms"]
        assert summary["p90_ms"] <= summary["p95_ms"]
        assert summary["p95_ms"] <= summary["p99_ms"]

    def test_latency_timeseries_has_percentiles(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/latency-stats/")
        ts = response.json()["result"]["timeseries"]
        data_buckets = [b for b in ts if b["request_count"] > 0]
        assert len(data_buckets) >= 1
        for field in ["avg_ms", "p50_ms", "p95_ms", "p99_ms"]:
            assert field in data_buckets[0]

    def test_latency_empty_data(self, auth_client, gateway_id):
        response = auth_client.get("/agentcc/analytics/latency-stats/")
        assert response.status_code == status.HTTP_200_OK
        summary = response.json()["result"]["summary"]
        assert summary["total_requests"] == 0
        assert summary["avg_ms"] == 0


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsErrorBreakdown:
    """Tests for GET /agentcc/analytics/error-breakdown/"""

    def test_error_breakdown_by_status_code(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/error-breakdown/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]

        assert result["total_requests"] == 10
        assert result["total_errors"] == 2
        assert result["overall_error_rate"] == 20.0
        assert "breakdown" in result
        assert "error_timeseries" in result

        # Check status codes present
        names = [b["name"] for b in result["breakdown"]]
        assert "500" in names
        assert "429" in names

    def test_error_breakdown_by_provider(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/error-breakdown/?group_by=provider"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        names = [b["name"] for b in result["breakdown"]]
        # Errors: 1 openai (500), 1 anthropic (429)
        assert "openai" in names
        assert "anthropic" in names

    def test_error_breakdown_by_model(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/error-breakdown/?group_by=model")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        names = [b["name"] for b in result["breakdown"]]
        assert "gpt-4" in names
        assert "claude-3" in names

    def test_error_breakdown_has_sample_messages(self, auth_client, analytics_logs):
        response = auth_client.get(
            "/agentcc/analytics/error-breakdown/?group_by=status_code"
        )
        result = response.json()["result"]
        for item in result["breakdown"]:
            assert "sample_error_message" in item

    def test_error_timeseries_has_rates(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/error-breakdown/")
        ts = response.json()["result"]["error_timeseries"]
        data_buckets = [b for b in ts if b["total_count"] > 0]
        assert len(data_buckets) >= 1
        for field in ["error_count", "total_count", "error_rate"]:
            assert field in data_buckets[0]

    def test_error_empty_data(self, auth_client, gateway_id):
        response = auth_client.get("/agentcc/analytics/error-breakdown/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total_errors"] == 0
        assert result["overall_error_rate"] == 0.0


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsModelComparison:
    """Tests for GET /agentcc/analytics/model-comparison/"""

    def test_all_models_comparison(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/model-comparison/")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "models" in result
        assert len(result["models"]) == 2  # gpt-4 and claude-3

        for model_data in result["models"]:
            for field in [
                "model",
                "provider",
                "request_count",
                "total_tokens",
                "avg_latency_ms",
                "p50_latency_ms",
                "p95_latency_ms",
                "error_rate",
                "cache_hit_rate",
                "total_cost",
            ]:
                assert field in model_data, f"Missing field: {field}"

    def test_filtered_models_comparison(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/model-comparison/?models=gpt-4")
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert len(result["models"]) == 1
        assert result["models"][0]["model"] == "gpt-4"

    def test_model_metrics_correctness(self, auth_client, analytics_logs):
        response = auth_client.get("/agentcc/analytics/model-comparison/?models=gpt-4")
        result = response.json()["result"]
        gpt4 = result["models"][0]

        # gpt-4 has 6 logs: 5 success + 1 error
        assert gpt4["request_count"] == 6
        assert gpt4["error_rate"] == round(1 / 6 * 100, 2)
        assert gpt4["provider"] == "openai"

    def test_model_comparison_empty(self, auth_client, gateway_id):
        response = auth_client.get("/agentcc/analytics/model-comparison/")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["result"]["models"]) == 0


@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsTagGroupBy:
    """Tests for grouping analytics by the application and service tags."""

    def test_usage_grouped_by_application(self, auth_client, tagged_logs):
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?group_by=application"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["group_by"] == "application"
        totals = {
            name: sum(point["request_count"] for point in points)
            for name, points in result["groups"].items()
        }
        assert totals == {"checkout": 2, "search": 1, "unknown": 1}

    def test_cost_grouped_by_service(self, auth_client, tagged_logs):
        response = auth_client.get(
            "/agentcc/analytics/cost-breakdown/?group_by=service"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["group_by"] == "service"
        counts = {row["name"]: row["request_count"] for row in result["breakdown"]}
        assert counts == {
            "recommendations": 1,
            "fraud-check": 1,
            "answer": 1,
            "unknown": 1,
        }

    def test_errors_grouped_by_application(self, auth_client, tagged_logs):
        response = auth_client.get(
            "/agentcc/analytics/error-breakdown/?group_by=application"
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["group_by"] == "application"
        breakdown = {row["name"]: row for row in result["breakdown"]}
        assert set(breakdown) == {"checkout", "search"}
        assert breakdown["checkout"]["error_count"] == 1
        assert (
            breakdown["checkout"]["sample_error_message"] == "checkout upstream timeout"
        )

    def test_usage_grouped_by_application_sums_the_tail_into_other(
        self, auth_client, tagged_logs, monkeypatch
    ):
        monkeypatch.setattr(analytics_service, "MAX_USAGE_TAG_GROUPS", 1)
        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?group_by=application"
        )
        assert response.status_code == status.HTTP_200_OK
        totals = {
            name: sum(point["request_count"] for point in points)
            for name, points in response.json()["result"]["groups"].items()
        }
        assert totals == {"checkout": 2, "Other": 2}

    def test_usage_other_application_never_splits_into_two_series(
        self, auth_client, organization, workspace, tagged_logs, monkeypatch
    ):
        for index in range(3):
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=f"tag-other-{index}",
                started_at=timezone.now(),
                latency_ms=100,
                metadata={"application": "Other"},
            )
        monkeypatch.setattr(analytics_service, "MAX_USAGE_TAG_GROUPS", 2)

        response = auth_client.get(
            "/agentcc/analytics/usage-timeseries/?group_by=application"
        )

        assert response.status_code == status.HTTP_200_OK
        groups = response.json()["result"]["groups"]
        totals = {
            name: sum(point["request_count"] for point in points)
            for name, points in groups.items()
        }
        assert totals == {"checkout": 2, "search": 1, "Other": 4}
        buckets = [point["bucket"] for point in groups["Other"]]
        assert len(buckets) == len(set(buckets))

    def test_cost_other_application_never_splits_into_two_rows(
        self, auth_client, organization, workspace, tagged_logs
    ):
        for index in range(3):
            AgentccRequestLog.objects.create(
                organization=organization,
                workspace=workspace,
                request_id=f"cost-other-{index}",
                started_at=timezone.now(),
                cost=Decimal("0.001000"),
                metadata={"application": "Other"},
            )

        response = auth_client.get(
            "/agentcc/analytics/cost-breakdown/?group_by=application&top_n=2"
        )

        assert response.status_code == status.HTTP_200_OK
        breakdown = response.json()["result"]["breakdown"]
        names = [row["name"] for row in breakdown]
        assert len(names) == len(set(names))
        counts = {row["name"]: row["request_count"] for row in breakdown}
        assert counts == {"checkout": 2, "search": 1, "Other": 4}

    def test_empty_application_groups_as_unknown(
        self, auth_client, organization, workspace, tagged_logs
    ):
        AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="tag-empty",
            started_at=timezone.now(),
            metadata={"application": ""},
        )
        response = auth_client.get(
            "/agentcc/analytics/cost-breakdown/?group_by=application"
        )
        assert response.status_code == status.HTTP_200_OK
        counts = {
            row["name"]: row["request_count"]
            for row in response.json()["result"]["breakdown"]
        }
        assert counts == {"checkout": 2, "search": 1, "unknown": 2}


def _find_dicts(node: object, key: str) -> list[dict]:
    """Every dict in a JSON document that has the given key."""
    found: list[dict] = []
    if isinstance(node, dict):
        if key in node:
            found.append(node)
        for value in node.values():
            found.extend(_find_dicts(value, key))
    elif isinstance(node, list):
        for value in node:
            found.extend(_find_dicts(value, key))
    return found
