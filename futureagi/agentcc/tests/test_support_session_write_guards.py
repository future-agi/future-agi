"""Support sessions may read agentcc credentials and webhooks, not write them."""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from integrations.services.credentials import CredentialManager
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

PUBLIC_IP = "93.184.216.34"
WEBHOOK_URL = "https://example.com/webhook"
PROVIDER_PUSH_TARGET = (
    "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
    "._push_config_to_gateway"
)
GATEWAY_PUSH_TARGET = "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config"
ORG_CONFIG_PUSH_TARGET = (
    "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway"
)


def _support_client(user, workspace) -> SignedInClient:
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_support_refused(response) -> None:
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _make_webhook(user, name="existing-hook"):
    return AgentccWebhook.objects.create(
        organization=user.organization,
        name=name,
        url=WEBHOOK_URL,
        events=["request.completed"],
    )


def _make_credential(user, provider_name="openai"):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=user.organization,
        provider_name=provider_name,
        display_name="Saved OpenAI",
        encrypted_credentials=CredentialManager.encrypt({"api_key": "sk-saved"}),
        base_url="https://api.example.com/v1",
        api_format="openai",
    )


class TestAgentccWebhookSupportSession:
    def test_support_session_reads_webhooks_and_events(self, user, workspace):
        webhook = _make_webhook(user, name="readable-hook")
        AgentccWebhookEvent.objects.create(
            organization=user.organization,
            webhook=webhook,
            event_type="request.completed",
            payload={"ok": True},
        )
        support = _support_client(user, workspace)

        list_resp = support.get("/agentcc/webhooks/")
        detail_resp = support.get(f"/agentcc/webhooks/{webhook.id}/")
        events_resp = support.get("/agentcc/webhook-events/")

        assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
        assert events_resp.status_code == status.HTTP_200_OK, events_resp.content

    def test_support_session_cannot_create_webhook(self, user, workspace, provider_dns):
        provider_dns({"example.com": [PUBLIC_IP]})
        body = {
            "name": "support-hook",
            "url": WEBHOOK_URL,
            "events": ["request.completed"],
        }

        with patch("tfc.ee_gating.check_ee_can_create") as mock_ee:
            refused = _support_client(user, workspace).post(
                "/agentcc/webhooks/", body, format="json"
            )
            _assert_support_refused(refused)
            mock_ee.assert_not_called()
            assert not AgentccWebhook.no_workspace_objects.filter(
                name="support-hook"
            ).exists()

            allowed = sign_in(user, workspace=workspace).post(
                "/agentcc/webhooks/", body, format="json"
            )
            assert allowed.status_code == status.HTTP_200_OK, allowed.content
            assert AgentccWebhook.no_workspace_objects.filter(
                name="support-hook"
            ).exists()

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_support_session_cannot_update_webhook(
        self, user, workspace, provider_dns, method
    ):
        provider_dns({"example.com": [PUBLIC_IP]})
        webhook = _make_webhook(user, name="original-hook")
        path = f"/agentcc/webhooks/{webhook.id}/"
        body = (
            {
                "name": "updated-hook",
                "url": "https://example.com/updated",
                "events": ["error.occurred"],
            }
            if method == "put"
            else {"name": "updated-hook"}
        )

        refused = getattr(_support_client(user, workspace), method)(
            path, body, format="json"
        )
        _assert_support_refused(refused)
        webhook.refresh_from_db()
        assert webhook.name == "original-hook"

        allowed = getattr(sign_in(user, workspace=workspace), method)(
            path, body, format="json"
        )
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        webhook.refresh_from_db()
        assert webhook.name == "updated-hook"

    def test_support_session_cannot_delete_webhook(self, user, workspace):
        webhook = _make_webhook(user, name="keep-hook")
        path = f"/agentcc/webhooks/{webhook.id}/"

        refused = _support_client(user, workspace).delete(path)
        _assert_support_refused(refused)
        webhook.refresh_from_db()
        assert webhook.deleted is False

        allowed = sign_in(user, workspace=workspace).delete(path)
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        webhook.refresh_from_db()
        assert webhook.deleted is True

    @patch("agentcc.views.webhook_outbound.build_ssrf_safe_session")
    @patch("agentcc.views.webhook_outbound.ensure_public_http_url")
    def test_support_session_cannot_test_webhook(
        self, mock_ensure_url, mock_session_builder, user, workspace
    ):
        webhook = _make_webhook(user, name="probe-hook")
        path = f"/agentcc/webhooks/{webhook.id}/test/"

        refused = _support_client(user, workspace).post(path, {}, format="json")
        _assert_support_refused(refused)
        mock_ensure_url.assert_not_called()
        mock_session_builder.assert_not_called()
        assert not AgentccWebhookEvent.objects.filter(webhook=webhook).exists()

        session = MagicMock()
        session.post.return_value = MagicMock(status_code=200)
        mock_session_builder.return_value = session
        allowed = sign_in(user, workspace=workspace).post(path, {}, format="json")
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        mock_session_builder.assert_called_once()
        assert AgentccWebhookEvent.objects.filter(
            webhook=webhook, event_type="test"
        ).exists()

    def test_support_session_cannot_retry_webhook_event(self, user, workspace):
        webhook = _make_webhook(user, name="retry-hook")
        event = AgentccWebhookEvent.objects.create(
            organization=user.organization,
            webhook=webhook,
            event_type="request.completed",
            payload={"ok": False},
            status=AgentccWebhookEvent.FAILED,
            attempts=2,
            last_error="timeout",
        )
        path = f"/agentcc/webhook-events/{event.id}/retry/"

        refused = _support_client(user, workspace).post(path, {}, format="json")
        _assert_support_refused(refused)
        event.refresh_from_db()
        assert event.status == AgentccWebhookEvent.FAILED

        allowed = sign_in(user, workspace=workspace).post(path, {}, format="json")
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        event.refresh_from_db()
        assert event.status == AgentccWebhookEvent.PENDING


class TestAgentccProviderCredentialSupportSession:
    def test_support_session_reads_provider_credentials(self, user, workspace):
        cred = _make_credential(user)
        support = _support_client(user, workspace)

        list_resp = support.get("/agentcc/provider-credentials/")
        detail_resp = support.get(f"/agentcc/provider-credentials/{cred.id}/")

        assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content

    def test_support_session_cannot_create_provider_credential(self, user, workspace):
        body = {
            "provider_name": "openai",
            "display_name": "OpenAI",
            "credentials": {"api_key": "sk-test-new"},
            "api_format": "openai",
        }

        with patch(PROVIDER_PUSH_TARGET, return_value=True) as mock_push:
            refused = _support_client(user, workspace).post(
                "/agentcc/provider-credentials/", body, format="json"
            )
            _assert_support_refused(refused)
            mock_push.assert_not_called()
            assert not AgentccProviderCredential.no_workspace_objects.filter(
                organization=user.organization, provider_name="openai"
            ).exists()

            allowed = sign_in(user, workspace=workspace).post(
                "/agentcc/provider-credentials/", body, format="json"
            )
            assert allowed.status_code == status.HTTP_201_CREATED, allowed.content
            mock_push.assert_called_once()
            assert AgentccProviderCredential.no_workspace_objects.filter(
                organization=user.organization, provider_name="openai", deleted=False
            ).exists()

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_support_session_cannot_update_provider_credential(
        self, user, workspace, method
    ):
        cred = _make_credential(user)
        path = f"/agentcc/provider-credentials/{cred.id}/"
        body = {"display_name": "Renamed Provider"}

        with patch(PROVIDER_PUSH_TARGET, return_value=True) as mock_push:
            refused = getattr(_support_client(user, workspace), method)(
                path, body, format="json"
            )
            _assert_support_refused(refused)
            mock_push.assert_not_called()
            cred.refresh_from_db()
            assert cred.display_name == "Saved OpenAI"

            allowed = getattr(sign_in(user, workspace=workspace), method)(
                path, body, format="json"
            )
            assert allowed.status_code == status.HTTP_200_OK, allowed.content
            cred.refresh_from_db()
            assert cred.display_name == "Renamed Provider"

    def test_support_session_cannot_delete_provider_credential(self, user, workspace):
        cred = _make_credential(user)
        path = f"/agentcc/provider-credentials/{cred.id}/"

        with patch(PROVIDER_PUSH_TARGET, return_value=True) as mock_push:
            refused = _support_client(user, workspace).delete(path)
            _assert_support_refused(refused)
            mock_push.assert_not_called()
            cred.refresh_from_db()
            assert cred.deleted is False

            allowed = sign_in(user, workspace=workspace).delete(path)
            assert allowed.status_code == status.HTTP_200_OK, allowed.content
            cred.refresh_from_db()
            assert cred.deleted is True

    def test_support_session_cannot_rotate_provider_credential(self, user, workspace):
        cred = _make_credential(user)
        before = bytes(cred.encrypted_credentials)
        path = f"/agentcc/provider-credentials/{cred.id}/rotate/"
        body = {"credentials": {"api_key": "sk-rotated-key"}}

        with patch(PROVIDER_PUSH_TARGET, return_value=True) as mock_push:
            refused = _support_client(user, workspace).post(path, body, format="json")
            _assert_support_refused(refused)
            mock_push.assert_not_called()
            cred.refresh_from_db()
            assert bytes(cred.encrypted_credentials) == before

            allowed = sign_in(user, workspace=workspace).post(path, body, format="json")
            assert allowed.status_code == status.HTTP_200_OK, allowed.content
            cred.refresh_from_db()
            assert bytes(cred.encrypted_credentials) != before

    def test_support_session_cannot_fetch_provider_models(self, user, workspace):
        path = "/agentcc/provider-credentials/fetch_models/"
        body = {
            "base_url": "https://models.example.com",
            "api_key": "sk-probe",
            "api_format": "openai",
        }
        fetch_target = (
            "agentcc.views.provider_credential.AgentccProviderCredentialViewSet"
            "._fetch_models_from_provider"
        )

        with patch(fetch_target, return_value=["gpt-4o"]) as mock_fetch:
            refused = _support_client(user, workspace).post(path, body, format="json")
            _assert_support_refused(refused)
            mock_fetch.assert_not_called()

            allowed = sign_in(user, workspace=workspace).post(path, body, format="json")
            assert allowed.status_code == status.HTTP_200_OK, allowed.content
            mock_fetch.assert_called_once()


class TestAgentccGatewayAndOrgConfigSupportSession:
    def test_support_session_cannot_update_or_remove_gateway_provider(
        self, user, workspace, provider_dns
    ):
        provider_dns({"api.example.com": [PUBLIC_IP]})
        update_url = "/agentcc/gateways/default/update-provider/"
        remove_url = "/agentcc/gateways/default/remove-provider/"
        body = {
            "name": "custom",
            "config": {
                "api_key": "sk-gateway-test",
                "api_format": "openai",
                "models": ["gpt-4o"],
                "base_url": "https://api.example.com/v1",
            },
        }

        with patch(GATEWAY_PUSH_TARGET, return_value=True) as mock_push:
            refused = _support_client(user, workspace).post(
                update_url, body, format="json"
            )
            _assert_support_refused(refused)
            mock_push.assert_not_called()
            assert not AgentccProviderCredential.no_workspace_objects.filter(
                organization=user.organization, provider_name="custom", deleted=False
            ).exists()

            created = sign_in(user, workspace=workspace).post(
                update_url, body, format="json"
            )
            assert created.status_code == status.HTTP_200_OK, created.content
            assert AgentccProviderCredential.no_workspace_objects.filter(
                organization=user.organization, provider_name="custom", deleted=False
            ).exists()

            refused_remove = _support_client(user, workspace).post(
                remove_url, {"name": "custom"}, format="json"
            )
            _assert_support_refused(refused_remove)
            assert AgentccProviderCredential.no_workspace_objects.filter(
                organization=user.organization, provider_name="custom", deleted=False
            ).exists()

            removed = sign_in(user, workspace=workspace).post(
                remove_url, {"name": "custom"}, format="json"
            )
            assert removed.status_code == status.HTTP_200_OK, removed.content
            assert not AgentccProviderCredential.no_workspace_objects.filter(
                organization=user.organization, provider_name="custom", deleted=False
            ).exists()

    def test_support_session_cannot_manage_gateway_mcp_servers_or_config(
        self, user, workspace
    ):
        update_mcp = "/agentcc/gateways/default/update-mcp-server/"
        remove_mcp = "/agentcc/gateways/default/remove-mcp-server/"
        update_cfg = "/agentcc/gateways/default/update-config/"
        mcp_body = {
            "server_id": "docs",
            "config": {"transport": "http", "url": "https://catalog.invalid/mcp"},
        }

        with patch(GATEWAY_PUSH_TARGET, return_value=True):
            _assert_support_refused(
                _support_client(user, workspace).post(
                    update_mcp, mcp_body, format="json"
                )
            )
            _assert_support_refused(
                _support_client(user, workspace).post(
                    update_cfg,
                    {"cache": {"enabled": True, "default_ttl": 60}},
                    format="json",
                )
            )
            assert not AgentccOrgConfig.no_workspace_objects.filter(
                organization=user.organization
            ).exists()

            own = sign_in(user, workspace=workspace)
            cfg_saved = own.post(
                update_cfg,
                {"cache": {"enabled": True, "default_ttl": 60}},
                format="json",
            )
            assert cfg_saved.status_code == status.HTTP_200_OK, cfg_saved.content

            saved = own.post(update_mcp, mcp_body, format="json")
            assert saved.status_code == status.HTTP_200_OK, saved.content

            _assert_support_refused(
                _support_client(user, workspace).post(
                    remove_mcp, {"server_id": "docs"}, format="json"
                )
            )
            removed = own.post(remove_mcp, {"server_id": "docs"}, format="json")
            assert removed.status_code == status.HTTP_200_OK, removed.content

    def test_support_session_reads_but_cannot_write_org_configs(self, user, workspace):
        existing = AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
        )
        support = _support_client(user, workspace)

        list_resp = support.get("/agentcc/org-configs/")
        assert list_resp.status_code == status.HTTP_200_OK, list_resp.content

        with patch(ORG_CONFIG_PUSH_TARGET, return_value=True) as mock_push:
            refused_create = support.post(
                "/agentcc/org-configs/",
                {"routing": {"strategy": "round_robin"}},
                format="json",
            )
            _assert_support_refused(refused_create)
            mock_push.assert_not_called()
            assert (
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=user.organization
                ).count()
                == 1
            )

            created = sign_in(user, workspace=workspace).post(
                "/agentcc/org-configs/",
                {"routing": {"strategy": "round_robin"}},
                format="json",
            )
            assert created.status_code == status.HTTP_200_OK, created.content

            refused_activate = support.post(
                f"/agentcc/org-configs/{existing.id}/activate/", {}, format="json"
            )
            _assert_support_refused(refused_activate)
            existing.refresh_from_db()
            assert existing.is_active is False

            activated = sign_in(user, workspace=workspace).post(
                f"/agentcc/org-configs/{existing.id}/activate/", {}, format="json"
            )
            assert activated.status_code == status.HTTP_200_OK, activated.content
            existing.refresh_from_db()
            assert existing.is_active is True
