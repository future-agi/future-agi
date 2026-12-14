"""
Agentcc Services Tests

Tests for GatewayClient, auth_bridge, and log_ingestion services.
"""

import hashlib
import importlib
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import httpx
import pytest
import structlog
from django.db import connection
from django.utils import timezone
from pydantic import ValidationError

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models import AgentccAPIKey, AgentccEmailAlert, AgentccRequestLog
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import (
    GatewayClient,
    GatewayClientError,
    _note_missing_admin_token,
    get_gateway_client,
    resolve_gateway_admin_url,
    resolve_gateway_internal_url,
)
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.services.webhook_delivery import deliver_webhook_events
from tfc.middleware.workspace_context import set_workspace_context


class TestMissingAdminTokenNotice:
    """Logged on import, so in every process that loads the client, one-off
    commands included."""

    @pytest.mark.parametrize(
        "deployment, level, quiet",
        [
            ("", "debug", "warning"),
            ("false", "debug", "warning"),
            ("US", "warning", "debug"),
        ],
    )
    def test_only_cloud_warns(self, monkeypatch, deployment, level, quiet):
        monkeypatch.setenv("CLOUD_DEPLOYMENT", deployment)
        with patch("agentcc.services.gateway_client.logger") as logger:
            _note_missing_admin_token("")

        getattr(logger, level).assert_called_once()
        getattr(logger, quiet).assert_not_called()

    def test_a_set_token_logs_nothing(self, monkeypatch):
        monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
        with patch("agentcc.services.gateway_client.logger") as logger:
            _note_missing_admin_token("admin-token")

        assert logger.method_calls == []


class TestGatewayClient:
    """Tests for GatewayClient HTTP client (mocked HTTP calls)."""

    def test_headers_with_token(self):
        client = GatewayClient("http://localhost:8080", admin_token="secret")
        headers = client._headers()
        assert headers["Authorization"] == "Bearer secret"

    def test_headers_without_token(self):
        client = GatewayClient("http://localhost:8080")
        headers = client._headers()
        assert "Authorization" not in headers

    def test_base_url_trailing_slash_stripped(self):
        client = GatewayClient("http://localhost:8080/")
        assert client.base_url == "http://localhost:8080"

    def test_internal_url_supports_legacy_env_name(self, monkeypatch):
        monkeypatch.delenv("AGENTCC_GATEWAY_INTERNAL_URL", raising=False)
        monkeypatch.setenv("AGENTCC_INTERNAL_URL", "http://legacy-gateway:8080")

        assert resolve_gateway_internal_url() == "http://legacy-gateway:8080"

    def test_internal_url_defaults_to_the_in_network_gateway(self, monkeypatch):
        # Inside a container, localhost:8090 is the container itself; the
        # gateway listens on agentcc-gateway:8080 (8090 is only the port
        # compose publishes on the host).
        monkeypatch.delenv("AGENTCC_GATEWAY_INTERNAL_URL", raising=False)
        monkeypatch.delenv("AGENTCC_INTERNAL_URL", raising=False)
        monkeypatch.delenv("AGENTCC_GATEWAY_URL", raising=False)

        assert resolve_gateway_internal_url() == "http://agentcc-gateway:8080"

    def test_internal_url_honours_an_explicit_gateway_url(self, monkeypatch):
        # Host-side tools reach the gateway on the published port.
        monkeypatch.delenv("AGENTCC_GATEWAY_INTERNAL_URL", raising=False)
        monkeypatch.delenv("AGENTCC_INTERNAL_URL", raising=False)
        monkeypatch.setenv("AGENTCC_GATEWAY_URL", "http://localhost:8090")

        assert resolve_gateway_internal_url() == "http://localhost:8090"

    def test_admin_url_prefers_dedicated_env_and_falls_back(self, monkeypatch):
        monkeypatch.setenv(
            "AGENTCC_GATEWAY_INTERNAL_URL", "http://agentcc-gateway:8080"
        )
        monkeypatch.setenv("AGENTCC_ADMIN_URL", "http://agentcc-gateway:8081")
        assert resolve_gateway_admin_url() == "http://agentcc-gateway:8081"

        monkeypatch.delenv("AGENTCC_ADMIN_URL", raising=False)
        assert resolve_gateway_admin_url() == "http://agentcc-gateway:8080"

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_admin_paths_route_to_admin_base_url(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"status":"ok"}'
        mock_resp.json.return_value = {"status": "ok"}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance

        client = GatewayClient(
            "http://agentcc-gateway:8080",
            "token",
            admin_base_url="http://agentcc-gateway:8081/",
        )
        client.get_config()
        assert mock_client_instance.request.call_args[0] == (
            "GET",
            "http://agentcc-gateway:8081/-/config",
        )

        client.health_check()
        assert mock_client_instance.request.call_args[0] == (
            "GET",
            "http://agentcc-gateway:8080/healthz",
        )

    def test_get_gateway_client_respects_patched_internal_url_when_admin_url_unset(
        self, monkeypatch
    ):
        monkeypatch.delenv("AGENTCC_ADMIN_URL", raising=False)
        with (
            patch(
                "agentcc.services.gateway_client.AGENTCC_ADMIN_URL",
                "",
            ),
            patch(
                "agentcc.services.gateway_client.AGENTCC_GATEWAY_INTERNAL_URL",
                "http://patched-gateway:8080",
            ),
        ):
            client = get_gateway_client()
            assert client.base_url == "http://patched-gateway:8080"
            assert client.admin_base_url == "http://patched-gateway:8080"

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_health_check(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"status":"ok"}'
        mock_resp.json.return_value = {"status": "ok"}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance

        client = GatewayClient("http://localhost:8080", "token")
        result = client.health_check()
        assert result == {"status": "ok"}

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_request_error_raises(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Internal Server Error"
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance

        client = GatewayClient("http://localhost:8080", "token")
        with pytest.raises(GatewayClientError) as exc_info:
            client.health_check()
        assert exc_info.value.status_code == 500

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_create_key_stringifies_metadata_for_gateway(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"id":"key_1"}'
        mock_resp.json.return_value = {"id": "key_1"}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance

        client = GatewayClient("http://localhost:8080", "token")
        client.create_key(
            "test-key",
            metadata={
                "updated": True,
                "attempt": 2,
                "labels": ["alpha", "beta"],
                "none": None,
            },
        )

        request_json = mock_client_instance.request.call_args.kwargs["json"]
        assert request_json["metadata"] == {
            "updated": "true",
            "attempt": "2",
            "labels": '["alpha","beta"]',
        }

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_create_key_sends_expires_at_only_when_given(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"id":"key_1"}'
        mock_resp.json.return_value = {"id": "key_1"}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance
        client = GatewayClient("http://localhost:8080", "token")

        def sent():
            return mock_client_instance.request.call_args.kwargs["json"]

        # A timezone-aware datetime is sent as its ISO form, offset included.
        expires = timezone.now() + timedelta(hours=1)
        client.create_key("expiring", expires_at=expires)
        assert sent()["expires_at"] == expires.isoformat()
        assert expires.isoformat().endswith("+00:00")

        # A string is sent as given; the gateway checks it.
        client.create_key("expiring", expires_at="2099-01-02T03:04:05Z")
        assert sent()["expires_at"] == "2099-01-02T03:04:05Z"

        # A key with no expiry sends no expires_at field at all.
        client.create_key("plain")
        assert sent()["name"] == "plain"
        assert "expires_at" not in sent()

        # A naive datetime names no instant: refused before anything is sent.
        mock_client_instance.request.reset_mock()
        with pytest.raises(ValueError):
            client.create_key("naive", expires_at=expires.replace(tzinfo=None))
        mock_client_instance.request.assert_not_called()

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_import_keys_sends_the_contract_shape(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"received":1,"loaded":1}'
        mock_resp.json.return_value = {"received": 1, "loaded": 1}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance
        key = {
            "id": "key_1",
            "name": "restored",
            "owner": "",
            "key_hash": "a" * 64,
            "key_prefix": "sk-agentcc-a...",
            "models": [],
            "providers": [],
            "metadata": {"org_id": "org-1"},
            "expires_at": None,
        }

        client = GatewayClient("http://localhost:8080", "token")
        assert client.import_keys([key]) == {"received": 1, "loaded": 1}

        request_json = mock_client_instance.request.call_args.kwargs["json"]
        # No expiry is sent as no field at all, as the contract types it.
        assert request_json == {
            "keys": [{k: v for k, v in key.items() if k != "expires_at"}]
        }

        # A field outside the contract, such as the raw key, is never sent.
        mock_client_instance.request.reset_mock()
        with pytest.raises(ValidationError):
            client.import_keys([{**key, "key": "sk-agentcc-raw"}])
        mock_client_instance.request.assert_not_called()

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_update_key_stringifies_metadata_for_gateway(self, mock_client_cls):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b'{"id":"key_1"}'
        mock_resp.json.return_value = {"id": "key_1"}
        mock_client_instance = MagicMock()
        mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
        mock_client_instance.__exit__ = MagicMock(return_value=False)
        mock_client_instance.request.return_value = mock_resp
        mock_client_cls.return_value = mock_client_instance

        client = GatewayClient("http://localhost:8080", "token")
        client.update_key("key_1", metadata={"updated": True})

        request_json = mock_client_instance.request.call_args.kwargs["json"]
        assert request_json["metadata"] == {"updated": "true"}

    @patch(
        "agentcc.services.gateway_client.AGENTCC_GATEWAY_URL",
        "http://localhost:8080",
    )
    @patch(
        "agentcc.services.gateway_client.AGENTCC_GATEWAY_INTERNAL_URL",
        "http://localhost:8080",
    )
    @patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN_PREVIOUS", "old-token")
    @pytest.mark.parametrize(
        ("current", "authorization"), [("env-token", "Bearer env-token"), ("", None)]
    )
    def test_get_gateway_client_factory(self, current, authorization):
        sent = []

        def record(request):
            sent.append(request.headers.get("Authorization"))
            return httpx.Response(200, json={})

        transport = httpx.MockTransport(record)
        with (
            patch("agentcc.services.gateway_client.AGENTCC_ADMIN_TOKEN", current),
            patch(
                "agentcc.services.gateway_client.httpx.Client",
                return_value=httpx.Client(transport=transport),
            ),
        ):
            client = get_gateway_client()
            assert isinstance(client, GatewayClient)
            assert client.base_url == "http://localhost:8080"
            client.get_config()
        assert sent == [authorization]


@pytest.mark.integration
class TestAuthBridge:
    """Tests for auth_bridge service (mocked gateway calls)."""

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_provision_key(self, mock_get_client, organization, workspace, user):
        mock_client = MagicMock()
        mock_client.create_key.return_value = {
            "id": "gw-new-key-id",
            "key": "pk-full-raw-key-123",
            "key_prefix": "pk-full",
            "name": "my-key",
            "owner": "test",
            "status": "active",
            "models": ["gpt-4"],
            "providers": ["openai"],
            "created_at": "2026-02-23T00:00:00Z",
        }
        mock_get_client.return_value = mock_client

        api_key, raw_key = auth_bridge.provision_key(
            name="my-key",
            owner="test",
            user=user,
            models=["gpt-4"],
            providers=["openai"],
        )

        assert isinstance(api_key, AgentccAPIKey)
        assert api_key.gateway_key_id == "gw-new-key-id"
        assert api_key.key_prefix == "pk-full"
        assert api_key.name == "my-key"
        assert raw_key == "pk-full-raw-key-123"

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_provision_key_does_not_attach_workspace_from_other_org(
        self, mock_get_client, organization, workspace, user, db
    ):
        other_org = Organization.objects.create(name="Other Organization")
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )

        mock_client = MagicMock()
        mock_client.create_key.return_value = {
            "id": "gw-cross-org-key-id",
            "key": "pk-cross-org-raw-key-123",
            "key_prefix": "pk-cross-org",
            "name": "cross-org-key",
            "owner": "test",
            "status": "active",
            "models": [],
            "providers": [],
            "created_at": "2026-02-23T00:00:00Z",
        }
        mock_get_client.return_value = mock_client

        set_workspace_context(
            workspace=other_workspace,
            organization=organization,
            user=user,
        )

        api_key, _ = auth_bridge.provision_key(
            name="cross-org-key",
            owner="test",
            user=user,
            organization=organization,
        )

        assert api_key.organization_id == organization.id
        assert api_key.workspace_id is None

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_revoke_key(self, mock_get_client, organization, workspace):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-to-revoke",
            name="revoke-me",
            organization=organization,
            workspace=workspace,
        )
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        result, gateway_failed = auth_bridge.revoke_key(key)
        assert result.status == AgentccAPIKey.REVOKED
        assert gateway_failed is False
        mock_client.revoke_key.assert_called_once_with("gw-to-revoke")

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_revoke_key_gateway_unreachable(
        self, mock_get_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-unreachable",
            name="revoke-unreachable",
            organization=organization,
            workspace=workspace,
        )
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError("unreachable")
        mock_get_client.return_value = mock_client

        # Should still mark as revoked locally
        result, gateway_failed = auth_bridge.revoke_key(key)
        assert result.status == AgentccAPIKey.REVOKED
        assert gateway_failed is True


class TestAuthBridgeKeyIdsAndSync:
    """Gateway key IDs that repeat across restarts, and Sync restoring keys."""

    @staticmethod
    def _gateway_key(key_id, raw_key):
        return {
            "id": key_id,
            "key": raw_key,
            "key_prefix": raw_key[:12] + "...",
            "name": "new-key",
            "owner": "",
            "status": "active",
            "models": [],
            "providers": [],
        }

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_provision_key_never_overwrites_another_keys_row(
        self, mock_get_client, organization, workspace, user
    ):
        older = AgentccAPIKey.objects.create(
            gateway_key_id="key_2",
            name="older-key",
            organization=organization,
            workspace=workspace,
            key_hash="a" * 64,
            key_prefix="sk-agentcc-a...",
        )
        mock_client = MagicMock()
        # A gateway whose ID counter restarted hands out key_2 again.
        mock_client.create_key.return_value = self._gateway_key(
            "key_2", "sk-agentcc-b" + "0" * 47
        )
        mock_get_client.return_value = mock_client

        with pytest.raises(auth_bridge.GatewayKeyIdCollision):
            auth_bridge.provision_key(name="new-key", user=user)

        older.refresh_from_db()
        assert older.name == "older-key"
        assert older.key_hash == "a" * 64
        assert (
            AgentccAPIKey.no_workspace_objects.filter(gateway_key_id="key_2").count()
            == 1
        )
        # The key the gateway just minted is discarded, not left orphaned.
        mock_client.revoke_key.assert_called_once_with("key_2")

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_provision_key_completes_a_row_a_racing_sync_stored(
        self, mock_get_client, organization, workspace, user
    ):
        raw_key = "sk-agentcc-c" + "0" * 47
        AgentccAPIKey.objects.create(
            gateway_key_id="key_raced",
            name="new-key",
            organization=organization,
            workspace=workspace,
            key_prefix=raw_key[:12] + "...",
        )
        mock_client = MagicMock()
        mock_client.create_key.return_value = self._gateway_key("key_raced", raw_key)
        mock_get_client.return_value = mock_client

        api_key, _ = auth_bridge.provision_key(name="new-key", user=user)

        assert api_key.gateway_key_id == "key_raced"
        assert api_key.key_hash == hashlib.sha256(raw_key.encode()).hexdigest()
        mock_client.revoke_key.assert_not_called()

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_pushes_keys_the_gateway_lost(
        self, mock_get_client, organization, workspace
    ):
        lost = AgentccAPIKey.objects.create(
            gateway_key_id="key_lost",
            name="lost-on-restart",
            organization=organization,
            workspace=workspace,
            key_hash="d" * 64,
            key_prefix="sk-agentcc-d...",
            allowed_models=["mock-gw"],
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key_expired",
            name="expired",
            organization=organization,
            workspace=workspace,
            key_hash="e" * 64,
            expires_at=timezone.now() - timedelta(days=1),
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key_revoked",
            name="revoked",
            organization=organization,
            workspace=workspace,
            key_hash="f" * 64,
            status=AgentccAPIKey.REVOKED,
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key_no_hash",
            name="imported-without-hash",
            organization=organization,
            workspace=workspace,
        )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {"data": []}
        mock_client.import_keys.return_value = {"received": 1, "loaded": 1}
        mock_get_client.return_value = mock_client

        with structlog.testing.capture_logs() as logs:
            synced = auth_bridge.sync_keys(org=organization)

        assert synced == 1
        (unrecoverable,) = [
            log for log in logs if log["event"] == "sync_keys_unrecoverable"
        ]
        assert unrecoverable["count"] == 1  # key_no_hash
        (pushed,), _ = mock_client.import_keys.call_args
        assert [k["id"] for k in pushed] == ["key_lost"]
        assert pushed[0]["key_hash"] == lost.key_hash
        assert pushed[0]["key_prefix"] == "sk-agentcc-d..."
        assert pushed[0]["models"] == ["mock-gw"]
        assert pushed[0]["metadata"]["org_id"] == str(organization.id)
        # What goes over the wire must be JSON, never the raw key.
        json.dumps(pushed)
        assert "key" not in pushed[0]

    @pytest.mark.parametrize("status_code", [404, 405])
    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_still_works_with_a_gateway_that_cannot_import_keys(
        self, mock_get_client, status_code, organization, workspace
    ):
        # A gateway older than POST /-/keys/sync: Sync reports the keys it
        # could not restore instead of failing.
        AgentccAPIKey.objects.create(
            gateway_key_id="key_lost",
            name="lost-on-restart",
            organization=organization,
            workspace=workspace,
            key_hash="d" * 64,
        )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {"data": []}
        mock_client.import_keys.side_effect = GatewayClientError(
            f"Gateway returned {status_code}: not found", status_code=status_code
        )
        mock_get_client.return_value = mock_client

        with structlog.testing.capture_logs() as logs:
            synced = auth_bridge.sync_keys(org=organization)

        assert synced == 0
        (warning,) = [
            log for log in logs if log["event"] == "sync_keys_missing_from_gateway"
        ]
        assert warning["log_level"] == "warning"
        assert warning["missing"] == 1

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_fails_when_the_gateway_refuses_the_import(
        self, mock_get_client, organization, workspace
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="key_lost",
            name="lost-on-restart",
            organization=organization,
            workspace=workspace,
            key_hash="d" * 64,
        )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {"data": []}
        mock_client.import_keys.side_effect = GatewayClientError(
            "Gateway returned 500: boom", status_code=500
        )
        mock_get_client.return_value = mock_client

        with pytest.raises(GatewayClientError):
            auth_bridge.sync_keys(org=organization)

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_revokes_on_the_gateway_what_django_revoked(
        self, mock_get_client, organization, workspace
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="key_missed_revoke",
            name="revoked-while-gateway-down",
            organization=organization,
            workspace=workspace,
            key_hash="1" * 64,
            key_prefix="sk-agentcc-1...",
            status=AgentccAPIKey.REVOKED,
        )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_missed_revoke",
                    "key_prefix": "sk-agentcc-1...",
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                }
            ]
        }
        mock_get_client.return_value = mock_client

        auth_bridge.sync_keys(org=organization)

        mock_client.revoke_key.assert_called_once_with("key_missed_revoke")
        mock_client.import_keys.assert_not_called()

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_never_stores_a_deleted_key_again(
        self, mock_get_client, organization, workspace
    ):
        deleted = AgentccAPIKey.objects.create(
            gateway_key_id="key_deleted",
            name="deleted-key",
            organization=organization,
            workspace=workspace,
            key_hash="3" * 64,
            key_prefix="sk-agentcc-3...",
        )
        deleted.delete()
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_deleted",
                    "key_prefix": "sk-agentcc-3...",
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                }
            ]
        }
        mock_get_client.return_value = mock_client

        auth_bridge.sync_keys(org=organization)

        assert not AgentccAPIKey.no_workspace_objects.filter(
            gateway_key_id="key_deleted"
        ).exists()
        assert (
            AgentccAPIKey._base_manager.filter(gateway_key_id="key_deleted").count()
            == 1
        )
        mock_client.revoke_key.assert_called_once_with("key_deleted")

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_leaves_a_row_alone_when_its_id_was_reissued(
        self, mock_get_client, organization, workspace
    ):
        other_org = Organization.objects.create(name="Other Organization")
        row = AgentccAPIKey.objects.create(
            gateway_key_id="key_2",
            name="other-orgs-key",
            organization=other_org,
            workspace=None,
            key_hash="2" * 64,
            key_prefix="sk-agentcc-2...",
        )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_2",
                    "key_prefix": "sk-agentcc-9...",
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                }
            ]
        }
        mock_get_client.return_value = mock_client

        auth_bridge.sync_keys(org=organization)

        row.refresh_from_db()
        assert row.organization_id == other_org.id
        assert row.name == "other-orgs-key"

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_stores_the_expiry_of_a_key_only_the_gateway_had(
        self, mock_get_client, organization, workspace
    ):
        org_metadata = {"org_id": str(organization.id)}
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_gateway_expiring",
                    "name": "expiring",
                    "key_prefix": "sk-agentcc-3...",
                    "status": "active",
                    "metadata": org_metadata,
                    # The gateway writes a key's expiry in RFC 3339, with up
                    # to nine fractional digits.
                    "expires_at": "2099-01-02T03:04:05.123456789Z",
                },
                {
                    "id": "key_gateway_plain",
                    "name": "plain",
                    "key_prefix": "sk-agentcc-4...",
                    "status": "active",
                    "metadata": org_metadata,
                },
            ]
        }
        mock_get_client.return_value = mock_client

        auth_bridge.sync_keys(org=organization)

        expiring = AgentccAPIKey.no_workspace_objects.get(
            gateway_key_id="key_gateway_expiring"
        )
        assert expiring.expires_at.isoformat() == "2099-01-02T03:04:05.123456+00:00"
        plain = AgentccAPIKey.no_workspace_objects.get(
            gateway_key_id="key_gateway_plain"
        )
        assert plain.expires_at is None

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_does_not_restore_a_key_deleted_while_the_push_is_built(
        self, mock_get_client, organization, workspace
    ):
        kept = AgentccAPIKey.objects.create(
            gateway_key_id="key_kept",
            name="kept",
            organization=organization,
            workspace=workspace,
            key_hash="4" * 64,
        )
        gone = AgentccAPIKey.objects.create(
            gateway_key_id="key_gone",
            name="deleted-mid-sync",
            organization=organization,
            workspace=workspace,
            key_hash="5" * 64,
        )
        build_payload = auth_bridge.gateway_key_payload

        def payload_while_a_delete_lands(key):
            # The key is deleted after the push's keys were read, before it is sent.
            if key.gateway_key_id == "key_gone":
                gone.delete()
            return build_payload(key)

        mock_client = MagicMock()
        mock_client.list_keys.return_value = {"data": []}
        mock_client.import_keys.return_value = {"received": 1, "loaded": 1}
        mock_get_client.return_value = mock_client

        with patch.object(
            auth_bridge, "gateway_key_payload", payload_while_a_delete_lands
        ):
            auth_bridge.sync_keys(org=organization)

        (pushed,), _ = mock_client.import_keys.call_args
        assert [entry["id"] for entry in pushed] == [kept.gateway_key_id]

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_goes_on_past_a_revoke_the_gateway_does_not_confirm(
        self, mock_get_client, organization, workspace
    ):
        for key_id, prefix in (("key_refused", "sk-r..."), ("key_revoked", "sk-v...")):
            AgentccAPIKey.objects.create(
                gateway_key_id=key_id,
                name=key_id,
                organization=organization,
                workspace=workspace,
                key_hash=hashlib.sha256(key_id.encode()).hexdigest(),
                key_prefix=prefix,
                status=AgentccAPIKey.REVOKED,
            )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": key_id,
                    "key_prefix": prefix,
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                }
                for key_id, prefix in (
                    ("key_refused", "sk-r..."),
                    ("key_revoked", "sk-v..."),
                )
            ]
        }

        def revoke(key_id):
            if key_id == "key_refused":
                raise GatewayClientError("Gateway returned 502", status_code=502)

        mock_client.revoke_key.side_effect = revoke
        mock_get_client.return_value = mock_client

        with structlog.testing.capture_logs() as logs:
            auth_bridge.sync_keys(org=organization)

        assert sorted(c.args[0] for c in mock_client.revoke_key.call_args_list) == [
            "key_refused",
            "key_revoked",
        ]
        (unconfirmed,) = [
            log for log in logs if log["event"] == "sync_keys_revokes_unconfirmed"
        ]
        assert unconfirmed["gateway_key_ids"] == ["key_refused"]

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_retire_key_counts_a_key_the_gateway_lacks_as_revoked(
        self, mock_get_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="key_not_on_gateway",
            name="not-on-gateway",
            organization=organization,
            workspace=workspace,
        )
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError(
            "Gateway returned 404: not found", status_code=404
        )
        mock_get_client.return_value = mock_client

        auth_bridge.retire_key(key)

        stored = AgentccAPIKey._base_manager.get(id=key.id)
        assert stored.status == AgentccAPIKey.REVOKED
        assert stored.deleted is True

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_revokes_and_never_loads_a_deleted_workspace_s_keys(
        self, mock_get_client, organization, workspace, user
    ):
        closed = Workspace.no_workspace_objects.create(
            name="Deleted workspace",
            organization=organization,
            is_default=False,
            is_active=False,
            created_by=user,
        )
        held = AgentccAPIKey.objects.create(
            gateway_key_id="key_held_by_gateway",
            name="held",
            organization=organization,
            workspace=closed,
            key_hash="6" * 64,
            key_prefix="sk-h...",
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key_lost_by_gateway",
            name="lost",
            organization=organization,
            workspace=closed,
            key_hash="7" * 64,
        )
        mock_client = MagicMock()
        mock_client.list_keys.return_value = {
            "data": [
                {
                    "id": "key_held_by_gateway",
                    "key_prefix": "sk-h...",
                    "status": "active",
                    "metadata": {"org_id": str(organization.id)},
                }
            ]
        }
        mock_get_client.return_value = mock_client

        auth_bridge.sync_keys(org=organization)

        mock_client.revoke_key.assert_called_once_with("key_held_by_gateway")
        held.refresh_from_db()
        assert held.status == AgentccAPIKey.REVOKED
        # Neither key is pushed back to the gateway or offered to its startup pull.
        mock_client.import_keys.assert_not_called()
        assert (
            not auth_bridge.gateway_loadable_keys(organization)
            .filter(workspace=closed)
            .exists()
        )

    def test_an_organization_key_with_no_workspace_stays_loadable(
        self, organization, workspace, user
    ):
        Workspace.no_workspace_objects.create(
            name="Another deleted workspace",
            organization=organization,
            is_default=False,
            is_active=False,
            created_by=user,
        )
        org_key = AgentccAPIKey.objects.create(
            gateway_key_id="key_org_wide",
            name="org-wide",
            organization=organization,
            workspace=None,
            key_hash="8" * 64,
        )
        # A new row takes the active workspace when saved; this key has none.
        from django.db.models import QuerySet

        QuerySet.update(
            AgentccAPIKey.no_workspace_objects.filter(pk=org_key.pk), workspace=None
        )
        org_key.refresh_from_db()
        assert org_key.workspace_id is None
        live_workspace_key = AgentccAPIKey.objects.create(
            gateway_key_id="key_live_workspace",
            name="live-workspace",
            organization=organization,
            workspace=workspace,
            key_hash="9" * 64,
        )

        loadable = set(
            auth_bridge.gateway_loadable_keys(organization).values_list("id", flat=True)
        )

        assert {org_key.id, live_workspace_key.id} <= loadable


def _gateway_answer(status_code, body):
    """An httpx client whose request returns ``status_code`` with ``body``."""
    instance = MagicMock()
    instance.__enter__ = MagicMock(return_value=instance)
    instance.__exit__ = MagicMock(return_value=False)
    instance.request.return_value = httpx.Response(
        status_code, content=body, request=httpx.Request("DELETE", "http://gw/")
    )
    return instance


class TestGatewayErrorCode:
    """The client keeps the gateway's structured error code, and nothing else."""

    @pytest.mark.parametrize(
        "body, code",
        [
            (
                b'{"error":{"type":"server_error","code":"key_not_held_tombstoned",'
                b'"message":"key not held here"}}',
                "key_not_held_tombstoned",
            ),
            (b'{"error":{"code":"Not A Code!"}}', "gateway_error"),
            (b"upstream unavailable", "gateway_error"),
            (b'{"error":"flat"}', "gateway_error"),
        ],
    )
    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_the_error_code_is_read_from_the_gateway_body(
        self, mock_client_cls, body, code
    ):
        mock_client_cls.return_value = _gateway_answer(503, body)

        with pytest.raises(GatewayClientError) as raised:
            GatewayClient("http://gw", "token").revoke_key("key_1")

        assert raised.value.status_code == 503
        assert raised.value.error_code == code


@pytest.mark.integration
class TestRetireKeyNotHeldByTheReplica:
    """A delete completes when the receiving gateway replica did not hold the key
    and recorded its revocation for every replica; every other refusal keeps the
    key."""

    @staticmethod
    def _key(organization, workspace, key_id):
        return AgentccAPIKey.objects.create(
            gateway_key_id=key_id,
            name=key_id,
            organization=organization,
            workspace=workspace,
        )

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_retire_key_completes_and_is_audited_as_unconfirmed(
        self, mock_get_client, organization, workspace
    ):
        from accounts.models.audit_log import AuditAction, AuditLog

        key = self._key(organization, workspace, "key_not_held")
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError(
            "Gateway returned 503: key not held here",
            status_code=503,
            error_code=auth_bridge.KEY_NOT_HELD_TOMBSTONED,
        )
        mock_get_client.return_value = mock_client

        auth_bridge.retire_key(key)

        stored = AgentccAPIKey._base_manager.get(id=key.id)
        assert stored.status == AgentccAPIKey.REVOKED
        assert stored.deleted is True
        (entry,) = AuditLog.no_workspace_objects.filter(
            target_id=key.id, action=AuditAction.GATEWAY_KEY_REVOKED
        )
        assert entry.metadata == {
            "gateway_key_id": "key_not_held",
            "gateway_unconfirmed": True,
            "gateway_error_class": "GatewayClientError",
            "gateway_error_code": auth_bridge.KEY_NOT_HELD_TOMBSTONED,
        }

    @pytest.mark.parametrize(
        "status_code, error_code",
        [
            (503, "revocation_not_broadcast"),
            (503, "key_not_held_id_broadcast"),
            (503, None),
            (502, "key_not_held_tombstoned"),
            (None, None),
        ],
        ids=[
            "not-broadcast",
            "unknown-code",
            "no-code",
            "other-status",
            "transport",
        ],
    )
    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_retire_key_keeps_the_key_on_any_other_refusal(
        self, mock_get_client, organization, workspace, status_code, error_code
    ):
        from accounts.models.audit_log import AuditLog

        key = self._key(organization, workspace, "key_refused")
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError(
            "refused", status_code=status_code, error_code=error_code
        )
        mock_get_client.return_value = mock_client

        with pytest.raises(GatewayClientError):
            auth_bridge.retire_key(key)

        key.refresh_from_db()
        assert key.status == AgentccAPIKey.ACTIVE
        assert key.deleted is False
        assert not AuditLog.no_workspace_objects.filter(target_id=key.id).exists()

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_a_404_still_completes_without_an_unconfirmed_mark(
        self, mock_get_client, organization, workspace
    ):
        from accounts.models.audit_log import AuditLog

        key = self._key(organization, workspace, "key_absent")
        mock_client = MagicMock()
        mock_client.revoke_key.side_effect = GatewayClientError(
            "Gateway returned 404", status_code=404, error_code="key_not_found"
        )
        mock_get_client.return_value = mock_client

        auth_bridge.retire_key(key)

        assert AgentccAPIKey._base_manager.get(id=key.id).deleted is True
        assert not AuditLog.no_workspace_objects.filter(target_id=key.id).exists()


@pytest.mark.integration
class TestLogIngestion:
    """Tests for log_ingestion service."""

    def test_ingest_request_logs(self, organization):
        # Create an API key so _resolve_org can find the org
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-ingest",
            name="ingest-key",
            organization=organization,
        )
        logs = [
            {
                "request_id": "ingest-1",
                "model": "gpt-4",
                "provider": "openai",
                "latency_ms": 100,
                "input_tokens": 50,
                "output_tokens": 25,
                "total_tokens": 75,
                "cost": 0.001,
                "status_code": 200,
                "auth_key_id": "test-key-for-ingest",
                "metadata": {"org_id": str(organization.id)},
            },
            {
                "request_id": "ingest-2",
                "model": "claude-3",
                "provider": "anthropic",
                "latency_ms": 200,
                "status_code": 200,
                "is_stream": True,
                "auth_key_id": "test-key-for-ingest",
                "metadata": {"org_id": str(organization.id)},
            },
        ]
        count = ingest_request_logs(logs)
        assert count == 2

    def test_ingest_empty_logs(self):
        count = ingest_request_logs([])
        assert count == 0

    def test_ingest_keeps_an_unrounded_tiny_provider_reported_cost(self, organization):
        """A vendor cost below the cost column's six places is stored without error,
        rounded in the column, and kept unrounded in the row's metadata."""
        from agentcc.models import AgentccRequestLog

        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-tiny-cost",
            name="tiny-cost-key",
            organization=organization,
        )
        count = ingest_request_logs(
            [
                {
                    "request_id": "ingest-tiny-cost",
                    "model": "openai/gpt-4o-mini",
                    "provider": "openrouter",
                    "input_tokens": 10,
                    "output_tokens": 1,
                    "total_tokens": 11,
                    "cost": 4e-07,
                    "status_code": 200,
                    "auth_key_id": "test-key-tiny-cost",
                    "metadata": {
                        "org_id": str(organization.id),
                        "cost": "0.0000004",
                        "cost_source": "provider_reported",
                    },
                }
            ]
        )
        assert count == 1
        row = AgentccRequestLog.no_workspace_objects.get(request_id="ingest-tiny-cost")
        assert row.cost == 0
        assert row.metadata["cost"] == "0.0000004"
        assert row.metadata["cost_source"] == "provider_reported"
        assert "cost_reported_zero" not in row.metadata

    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_ingest_creates_request_completed_webhook_events(
        self, mock_deliver_webhook_events, organization
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-webhooks",
            name="webhook-key",
            organization=organization,
        )
        webhook = AgentccWebhook.objects.create(
            organization=organization,
            name="req-complete",
            url="https://example.com/webhook",
            events=["request.completed"],
            is_active=True,
        )

        logs = [
            {
                "request_id": "wh-dispatch-1",
                "model": "gpt-4",
                "provider": "openai",
                "status_code": 200,
                "auth_key_id": "test-key-for-webhooks",
                "metadata": {"org_id": str(organization.id)},
            }
        ]

        count = ingest_request_logs(logs)

        assert count == 1
        assert (
            AgentccWebhookEvent.no_workspace_objects.filter(
                webhook=webhook,
                event_type="request.completed",
                status=AgentccWebhookEvent.PENDING,
            ).count()
            == 1
        )
        mock_deliver_webhook_events.assert_called_once_with(
            org_id=organization.id,
            limit=100,
        )

    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_ingest_maps_error_and_guardrail_events(
        self, mock_deliver_webhook_events, organization
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-event-map",
            name="event-map-key",
            organization=organization,
        )
        AgentccWebhook.objects.create(
            organization=organization,
            name="all-events",
            url="https://example.com/events",
            events=["request.completed", "error.occurred", "guardrail.triggered"],
            is_active=True,
        )

        logs = [
            {
                "request_id": "wh-dispatch-2",
                "model": "gpt-4",
                "provider": "openai",
                "status_code": 429,
                "is_error": True,
                "guardrail_triggered": True,
                "auth_key_id": "test-key-for-event-map",
                "metadata": {"org_id": str(organization.id)},
            }
        ]

        count = ingest_request_logs(logs)

        assert count == 1
        event_types = set(
            AgentccWebhookEvent.no_workspace_objects.filter(
                payload__request_id="wh-dispatch-2"
            ).values_list("event_type", flat=True)
        )
        assert event_types == {
            "request.completed",
            "error.occurred",
            "guardrail.triggered",
        }
        assert mock_deliver_webhook_events.call_count == 1

    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_resent_batch_adds_no_rows_or_webhook_events(
        self, mock_deliver_webhook_events, organization
    ):
        # The gateway resends a batch whose response it did not get in time.
        # Each resend used to add the same rows, and fire the webhooks, again.
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-resend",
            name="resend-key",
            organization=organization,
        )
        webhook = AgentccWebhook.objects.create(
            organization=organization,
            name="resend-hook",
            url="https://example.com/webhook",
            events=["request.completed"],
            is_active=True,
        )
        logs = [
            {
                "request_id": f"resend-{i}",
                "model": "gpt-4",
                "provider": "openai",
                "status_code": 200,
                "cost": 0.01,
                "auth_key_id": "test-key-for-resend",
                "metadata": {"org_id": str(organization.id)},
            }
            for i in range(2)
        ]

        assert ingest_request_logs(logs) == 2
        assert ingest_request_logs(logs) == 0
        assert (
            ingest_request_logs(logs + [{**logs[0], "request_id": "resend-new"}]) == 1
        )

        rows = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
        assert sorted(rows.values_list("request_id", flat=True)) == [
            "resend-0",
            "resend-1",
            "resend-new",
        ]
        assert (
            AgentccWebhookEvent.no_workspace_objects.filter(webhook=webhook).count()
            == 3
        )
        assert mock_deliver_webhook_events.call_count == 2

    def test_rows_without_a_request_id_are_all_kept(self, organization):
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-blank-id",
            name="blank-id-key",
            organization=organization,
        )
        entry = {
            "model": "gpt-4",
            "status_code": 200,
            "auth_key_id": "test-key-for-blank-id",
            "metadata": {"org_id": str(organization.id)},
        }

        assert ingest_request_logs([entry, entry]) == 2
        assert (
            AgentccRequestLog.no_workspace_objects.filter(
                organization=organization, request_id=""
            ).count()
            == 2
        )

    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_budget_refusal_raises_budget_exceeded(
        self, mock_deliver_webhook_events, organization
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-budget-event",
            name="budget-event-key",
            organization=organization,
        )
        webhook = AgentccWebhook.objects.create(
            organization=organization,
            name="budget",
            url="https://example.com/budget",
            events=["budget.exceeded"],
            is_active=True,
        )
        refused = {
            "model": "gpt-5.5",
            "status_code": 429,
            "auth_key_id": "test-key-for-budget-event",
            "metadata": {"org_id": str(organization.id)},
        }

        ingest_request_logs(
            [
                {
                    **refused,
                    "request_id": "budget-refused",
                    "error_code": "org_budget_exceeded",
                },
                {
                    **refused,
                    "request_id": "rate-limited",
                    "error_code": "rate_limit_exceeded",
                },
            ]
        )

        events = AgentccWebhookEvent.no_workspace_objects.filter(webhook=webhook)
        assert [(e.event_type, e.payload["request_id"]) for e in events] == [
            ("budget.exceeded", "budget-refused")
        ]

    @patch("agentcc.services.email_sender.send_alert_email_activity.apply_async")
    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_email_alert_starts_once_per_cooldown_off_the_request(
        self, mock_deliver_webhook_events, mock_start, organization
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="test-key-for-email-alert",
            name="email-alert-key",
            organization=organization,
        )
        alert = AgentccEmailAlert.objects.create(
            organization=organization,
            name="errors",
            recipients=["ops@example.com"],
            events=["error.occurred"],
            provider="sendgrid",
            cooldown_minutes=5,
        )
        entry = {
            "model": "gpt-5.5",
            "auth_key_id": "test-key-for-email-alert",
            "metadata": {"org_id": str(organization.id)},
        }
        failed = {**entry, "status_code": 500, "error_message": "upstream failed"}

        ingest_request_logs([{**entry, "request_id": "email-ok", "status_code": 200}])
        assert mock_start.call_count == 0

        # One send for the batch, naming the first failed request, started in
        # the background; ingestion does not wait on the mail provider.
        ingest_request_logs(
            [
                {**failed, "request_id": "email-failed-1"},
                {**failed, "request_id": "email-failed-2"},
            ]
        )
        assert mock_start.call_count == 1
        alert_id, event_type, context = mock_start.call_args.kwargs["args"]
        assert (alert_id, event_type) == (str(alert.id), "error.occurred")
        assert context["request_id"] == "email-failed-1"
        assert mock_start.call_args.kwargs["dispatch_timeout_seconds"] == 5
        alert.refresh_from_db()
        assert alert.last_triggered_at is not None

        # The cooldown started when the alert fired, whatever the send does.
        ingest_request_logs([{**failed, "request_id": "email-failed-3"}])
        assert mock_start.call_count == 1

        AgentccEmailAlert.no_workspace_objects.filter(id=alert.id).update(
            last_triggered_at=timezone.now() - timedelta(minutes=6)
        )
        ingest_request_logs([{**failed, "request_id": "email-failed-4"}])
        assert mock_start.call_count == 2

    @patch(
        "agentcc.services.email_sender._send_via_sendgrid",
        return_value={"success": True},
    )
    def test_email_alert_activity_sends_inside_the_cooldown_it_started(
        self, mock_send, organization
    ):
        from agentcc.services.email_sender import send_alert_email_activity

        alert = AgentccEmailAlert.objects.create(
            organization=organization,
            name="errors",
            recipients=["ops@example.com"],
            events=["error.occurred"],
            provider="sendgrid",
            cooldown_minutes=5,
            last_triggered_at=timezone.now(),
        )

        # The function itself: the activity wrapper closes the test's DB connection.
        send_alert_email_activity._original_func(
            str(alert.id), "error.occurred", {"request_id": "email-failed-1"}
        )

        assert mock_send.call_count == 1
        _, recipients, subject, body = mock_send.call_args.args
        assert recipients == ["ops@example.com"]
        assert "Error Occurred" in subject
        assert "email-failed-1" in body


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_request_log_migration_keeps_one_row_per_request(organization):
    """Runs migration 0029's own code over duplicates saved before it existed.

    Transactional, because CREATE INDEX CONCURRENTLY cannot run in a
    transaction block.
    """
    migration = importlib.import_module(
        "agentcc.migrations.0029_request_log_unique_request_id"
    )
    with connection.cursor() as cursor:
        cursor.execute(migration._DROP_INDEX_SQL)

    now = timezone.now()
    kept = None
    for minutes in (3, 2, 1):
        row = AgentccRequestLog.no_workspace_objects.create(
            organization=organization, request_id="dup-1", model="gpt-4"
        )
        AgentccRequestLog.no_workspace_objects.filter(id=row.id).update(
            created_at=now - timedelta(minutes=minutes)
        )
        kept = kept or row
    for _ in range(2):
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization, request_id="", model="gpt-4"
        )
    AgentccRequestLog.no_workspace_objects.create(
        organization=organization, request_id="single", model="gpt-4"
    )

    migration._dedupe_and_build_index(connection)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = %s",
            [migration._INDEX],
        )
        assert cursor.fetchone() == (True,)

    live = AgentccRequestLog.no_workspace_objects.filter(organization=organization)
    assert list(live.filter(request_id="dup-1").values_list("id", flat=True)) == [
        kept.id
    ]
    assert live.filter(request_id="").count() == 2
    assert live.filter(request_id="single").count() == 1
    assert (
        AgentccRequestLog.all_objects.filter(request_id="dup-1", deleted=True).count()
        == 2
    )


@pytest.mark.integration
class TestWebhookDelivery:
    @patch("agentcc.services.webhook_delivery.build_ssrf_safe_session")
    def test_retryable_failure_stays_pending(self, mock_build_session, organization):
        webhook = AgentccWebhook.objects.create(
            organization=organization,
            name="retry-webhook",
            url="https://example.com/fail",
            events=["request.completed"],
            is_active=True,
        )
        event = AgentccWebhookEvent.objects.create(
            organization=organization,
            webhook=webhook,
            event_type="request.completed",
            payload={"event": "request.completed", "request_id": "retry-1"},
            status=AgentccWebhookEvent.PENDING,
            attempts=0,
            max_attempts=5,
        )

        http = MagicMock()
        resp = MagicMock()
        resp.status_code = 500
        resp.text = "server error"
        http.post.return_value = resp
        mock_build_session.return_value = http

        result = deliver_webhook_events(event_ids=[event.id], limit=10)

        event.refresh_from_db()
        assert result["delivered"] == 0
        assert result["failed"] == 1
        assert event.status == AgentccWebhookEvent.PENDING
        assert event.attempts == 1
        assert event.next_retry_at is not None
