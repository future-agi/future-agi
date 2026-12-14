"""Real HTTP tests for integration connection host_url credential re-entry.

Changing an integration connection's destination (``host_url``) via
``PATCH`` or ``PUT /integrations/connections/{pk}/`` must require fresh
re-entry of every stored credential and must never send or retain previously
saved credentials against the new destination.
"""

import socket
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status as http_status

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from integrations.views.integration_connection import (
    HOST_URL_CHANGE_NEEDS_CREDENTIALS_MESSAGE,
    HOST_URL_CHANGE_RECONNECT_MESSAGE,
)
from tfc.utils import ssrf_guard

PUBLIC_IP = "93.184.216.34"
TEST_HOSTS = frozenset(
    {
        "langfuse.example.com",
        "other.example.com",
        "new-langfuse.example.com",
        "us.i.posthog.com",
        "eu.i.posthog.com",
        "posthog.com",
    }
)


def _connection_url(connection_id):
    return f"/integrations/connections/{connection_id}/"


def _error_message(response):
    body = response.json()
    return str(body.get("result") or body.get("detail") or "")


def _langfuse_ok_response():
    return SimpleNamespace(
        status_code=200,
        json=lambda: {"data": [], "meta": {"totalItems": 0}},
    )


def _langfuse_unauthorized_response():
    return SimpleNamespace(status_code=401, json=lambda: {})


@pytest.fixture(autouse=True)
def _public_test_dns(monkeypatch):
    """Resolve synthetic documentation hosts to a public IP without network."""
    real_getaddrinfo = ssrf_guard.socket.getaddrinfo

    def _getaddrinfo(host, port, *args, **kwargs):
        if host in TEST_HOSTS:
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (PUBLIC_IP, port or 0),
                )
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", _getaddrinfo)


@pytest.mark.django_db
@pytest.mark.api
class TestIntegrationHostUrlCredentialReentry:
    @pytest.mark.parametrize("method", ["patch", "put"])
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                {"host_url": "https://other.example.com"},
                id="host_url_only",
            ),
            pytest.param(
                {
                    "host_url": "https://other.example.com",
                    "public_key": "pk-lf-partial",
                },
                id="host_url_with_public_key_only",
            ),
            pytest.param(
                {
                    "host_url": "https://other.example.com",
                    "secret_key": "sk-lf-partial",
                },
                id="host_url_with_secret_key_only",
            ),
            pytest.param(
                {"host_url": "http://langfuse.example.com"},
                id="scheme_downgrade",
            ),
            pytest.param(
                {"host_url": "https://langfuse.example.com:8443"},
                id="port_change",
            ),
            pytest.param(
                {"host_url": "https://langfuse.example.com/proxy"},
                id="path_change",
            ),
            pytest.param(
                {"host_url": "https://langfuse.example.com?extra=1"},
                id="query_change",
            ),
        ],
    )
    def test_host_url_change_without_all_credentials_is_rejected(
        self,
        signed_in_client,
        integration_connection,
        sample_credentials,
        method,
        payload,
    ):
        original_host = integration_connection.host_url
        with patch("integrations.services.outbound.request") as mock_outbound:
            resp = getattr(signed_in_client, method)(
                _connection_url(integration_connection.id),
                payload,
                format="json",
            )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.data
        assert HOST_URL_CHANGE_NEEDS_CREDENTIALS_MESSAGE in _error_message(resp)
        mock_outbound.assert_not_called()

        integration_connection.refresh_from_db()
        assert integration_connection.host_url == original_host
        assert integration_connection.display_name == "Test Langfuse"
        stored = CredentialManager.decrypt(
            bytes(integration_connection.encrypted_credentials)
        )
        assert stored == sample_credentials

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_host_url_change_with_reentered_credentials_uses_only_new_secrets(
        self,
        signed_in_client,
        error_connection,
        sample_credentials,
        method,
    ):
        payload = {
            "host_url": "https://new-langfuse.example.com",
            "public_key": "pk-lf-fresh9999",
            "secret_key": "sk-lf-fresh9999",
            "display_name": "Migrated Langfuse",
        }
        with patch(
            "integrations.services.outbound.request",
            return_value=_langfuse_ok_response(),
        ) as mock_outbound:
            resp = getattr(signed_in_client, method)(
                _connection_url(error_connection.id),
                payload,
                format="json",
            )

        assert resp.status_code == http_status.HTTP_200_OK, resp.data
        assert mock_outbound.call_count >= 1
        for call in mock_outbound.call_args_list:
            assert call.kwargs["url"].startswith("https://new-langfuse.example.com/")
            assert call.kwargs["auth"] == ("pk-lf-fresh9999", "sk-lf-fresh9999")
            assert sample_credentials["secret_key"] not in call.kwargs["auth"]
            assert sample_credentials["public_key"] not in call.kwargs["auth"]

        error_connection.refresh_from_db()
        assert error_connection.host_url == "https://new-langfuse.example.com"
        assert error_connection.display_name == "Migrated Langfuse"
        assert error_connection.status == ConnectionStatus.ACTIVE
        assert error_connection.status_message == ""
        stored = CredentialManager.decrypt(
            bytes(error_connection.encrypted_credentials)
        )
        assert stored == {
            "public_key": "pk-lf-fresh9999",
            "secret_key": "sk-lf-fresh9999",
        }

    def test_host_url_change_failed_validation_leaves_db_untouched(
        self,
        signed_in_client,
        integration_connection,
        sample_credentials,
    ):
        payload = {
            "host_url": "https://new-langfuse.example.com",
            "public_key": "pk-lf-bad",
            "secret_key": "sk-lf-bad",
            "display_name": "Should Not Persist",
        }
        with patch(
            "integrations.services.outbound.request",
            return_value=_langfuse_unauthorized_response(),
        ) as mock_outbound:
            resp = signed_in_client.patch(
                _connection_url(integration_connection.id),
                payload,
                format="json",
            )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.data
        mock_outbound.assert_called_once()
        assert mock_outbound.call_args.kwargs["auth"] == ("pk-lf-bad", "sk-lf-bad")

        integration_connection.refresh_from_db()
        assert integration_connection.host_url == "https://langfuse.example.com"
        assert integration_connection.display_name == "Test Langfuse"
        stored = CredentialManager.decrypt(
            bytes(integration_connection.encrypted_credentials)
        )
        assert stored == sample_credentials

    @pytest.mark.parametrize(
        "same_host",
        [
            "https://langfuse.example.com",
            "https://langfuse.example.com/",
            "HTTPS://LANGFUSE.EXAMPLE.COM:443/",
        ],
    )
    def test_same_destination_allows_metadata_and_single_key_update(
        self,
        signed_in_client,
        integration_connection,
        sample_credentials,
        same_host,
    ):
        with patch("integrations.services.outbound.request") as mock_outbound:
            meta_resp = signed_in_client.patch(
                _connection_url(integration_connection.id),
                {"host_url": same_host, "display_name": "Updated Title"},
                format="json",
            )

        assert meta_resp.status_code == http_status.HTTP_200_OK, meta_resp.data
        mock_outbound.assert_not_called()
        integration_connection.refresh_from_db()
        assert integration_connection.display_name == "Updated Title"
        assert integration_connection.host_url == "https://langfuse.example.com"

        with patch(
            "integrations.services.outbound.request",
            return_value=_langfuse_ok_response(),
        ) as mock_outbound:
            key_resp = signed_in_client.patch(
                _connection_url(integration_connection.id),
                {"host_url": same_host, "public_key": "pk-lf-rotated"},
                format="json",
            )

        assert key_resp.status_code == http_status.HTTP_200_OK, key_resp.data
        assert mock_outbound.call_count >= 1
        first_call = mock_outbound.call_args_list[0]
        expected_url = "https://langfuse.example.com/api/public/projects"
        assert first_call.kwargs["url"] == expected_url
        assert first_call.kwargs["auth"] == (
            "pk-lf-rotated",
            sample_credentials["secret_key"],
        )

    @pytest.mark.parametrize("method", ["patch", "put"])
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                {"host_url": "https://other.example.com"},
                id="host_url_only",
            ),
            pytest.param(
                {
                    "host_url": "https://other.example.com",
                    "public_key": "pk-dummy",
                    "secret_key": "sk-dummy",
                },
                id="host_url_with_unrelated_keypair",
            ),
        ],
    )
    def test_non_keypair_platform_rejects_host_url_change_without_sending_api_key(
        self,
        signed_in_client,
        organization,
        workspace,
        user,
        method,
        payload,
    ):
        posthog_conn = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            platform=IntegrationPlatform.POSTHOG,
            display_name="PostHog Prod",
            host_url="https://us.i.posthog.com",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "phc_real_secret_value"}
            ),
            external_project_name="posthog-prod",
            status=ConnectionStatus.ACTIVE,
        )

        with patch("integrations.services.outbound.request") as mock_outbound:
            resp = getattr(signed_in_client, method)(
                _connection_url(posthog_conn.id),
                payload,
                format="json",
            )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.data
        assert HOST_URL_CHANGE_RECONNECT_MESSAGE in _error_message(resp)
        assert HOST_URL_CHANGE_NEEDS_CREDENTIALS_MESSAGE not in _error_message(resp)
        mock_outbound.assert_not_called()

        posthog_conn.refresh_from_db()
        assert posthog_conn.host_url == "https://us.i.posthog.com"
        stored = CredentialManager.decrypt(bytes(posthog_conn.encrypted_credentials))
        assert stored == {"api_key": "phc_real_secret_value"}

    def test_posthog_same_resolved_host_allows_display_name_update(
        self,
        signed_in_client,
        organization,
        workspace,
        user,
    ):
        posthog_conn = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            platform=IntegrationPlatform.POSTHOG,
            display_name="PostHog US",
            host_url="https://us.i.posthog.com",
            encrypted_credentials=CredentialManager.encrypt(
                {"api_key": "phc_real_secret_value"}
            ),
            external_project_name="posthog-us",
            status=ConnectionStatus.ACTIVE,
        )

        with patch("integrations.services.outbound.request") as mock_outbound:
            resp = signed_in_client.patch(
                _connection_url(posthog_conn.id),
                {"host_url": "https://posthog.com", "display_name": "PostHog Renamed"},
                format="json",
            )

        assert resp.status_code == http_status.HTTP_200_OK, resp.data
        mock_outbound.assert_not_called()
        posthog_conn.refresh_from_db()
        assert posthog_conn.display_name == "PostHog Renamed"
        assert posthog_conn.host_url == "https://us.i.posthog.com"

    def test_undecryptable_stored_credentials_fail_closed_on_host_url_change(
        self,
        signed_in_client,
        organization,
        workspace,
        user,
        int_project,
    ):
        corrupted = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            created_by=user,
            platform=IntegrationPlatform.LANGFUSE,
            display_name="Corrupted Langfuse",
            host_url="https://langfuse.example.com",
            encrypted_credentials=b"not-valid-fernet-bytes",
            project=int_project,
            external_project_name="corrupted-proj",
            status=ConnectionStatus.ACTIVE,
        )

        with patch("integrations.services.outbound.request") as mock_outbound:
            resp = signed_in_client.patch(
                _connection_url(corrupted.id),
                {
                    "host_url": "https://other.example.com",
                    "public_key": "pk-lf-new",
                    "secret_key": "sk-lf-new",
                },
                format="json",
            )

        assert resp.status_code == http_status.HTTP_400_BAD_REQUEST, resp.data
        assert HOST_URL_CHANGE_NEEDS_CREDENTIALS_MESSAGE in _error_message(resp)
        mock_outbound.assert_not_called()
        corrupted.refresh_from_db()
        assert corrupted.host_url == "https://langfuse.example.com"
