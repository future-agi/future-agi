"""Stored forms are never accepted as input, and a client secret that no
longer reads starts a new registration. All values here are synthetic."""

import base64
import socket
from types import SimpleNamespace

import pytest
from django.test import override_settings

from agentcc.services.credential_manager import decrypt_token, encrypt_token
from ee.falcon_ai import oauth_client, outbound
from ee.falcon_ai.models import MCPConnector
from tfc.utils import ssrf_guard

LIST_URL = "/falcon-ai/mcp-connectors/"
SERVER_URL = "https://mcp.example.com/mcp"
KEY_ONE = base64.urlsafe_b64encode(b"1" * 32).decode()
KEY_TWO = base64.urlsafe_b64encode(b"2" * 32).decode()
STORED_LOOKING = "enc::synthetic-ciphertext"
REFUSED = "The header value is not in a form that can be accepted."


@pytest.fixture
def dns(monkeypatch):
    original = ssrf_guard.socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host != "mcp.example.com":
            return original(host, port, *args, **kwargs)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))
        ]

    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.delenv(outbound.ALLOW_PRIVATE_ENV, raising=False)


@pytest.fixture
def integration_key(monkeypatch):
    monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEY", KEY_ONE)
    with override_settings(INTEGRATION_ENCRYPTION_KEY=KEY_ONE):
        yield


def _body(value):
    return {
        "name": "Synthetic connector",
        "server_url": SERVER_URL,
        "auth_type": "bearer",
        "auth_header_value": value,
    }


@pytest.mark.django_db
class TestStoredFormRefused:
    def test_create_refuses_a_stored_looking_value(
        self, auth_client, workspace, dns, integration_key
    ):
        resp = auth_client.post(LIST_URL, _body(STORED_LOOKING), format="json")

        assert resp.status_code == 400, resp.content
        assert STORED_LOOKING not in resp.content.decode()
        assert not MCPConnector.objects.filter(workspace=workspace).exists()

    def test_create_with_a_normal_value_works(
        self, auth_client, workspace, dns, integration_key
    ):
        resp = auth_client.post(LIST_URL, _body("synthetic-value"), format="json")

        assert resp.status_code == 201, resp.content
        stored = MCPConnector.objects.get(workspace=workspace).auth_header_value
        assert decrypt_token(stored) == "synthetic-value"

    def test_update_refuses_a_stored_looking_value(
        self, auth_client, user, workspace, dns, integration_key
    ):
        connector = MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Synthetic connector",
            server_url=SERVER_URL,
            auth_type="bearer",
            auth_header_value=encrypt_token("synthetic-value"),
            created_by=user,
        )
        before = connector.auth_header_value

        resp = auth_client.patch(
            f"{LIST_URL}{connector.id}/",
            {"auth_header_value": STORED_LOOKING},
            format="json",
        )

        assert resp.status_code == 400, resp.content
        assert STORED_LOOKING not in resp.content.decode()
        connector.refresh_from_db()
        assert connector.auth_header_value == before

    def test_update_with_a_normal_value_works(
        self, auth_client, user, workspace, dns, integration_key
    ):
        connector = MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Synthetic connector",
            server_url=SERVER_URL,
            auth_type="bearer",
            created_by=user,
        )

        resp = auth_client.patch(
            f"{LIST_URL}{connector.id}/",
            {"auth_header_value": "synthetic-new-value"},
            format="json",
        )

        assert resp.status_code == 200, resp.content
        connector.refresh_from_db()
        assert decrypt_token(connector.auth_header_value) == "synthetic-new-value"


def _oauth_connector(secret):
    return SimpleNamespace(
        name="Synthetic connector",
        server_url=SERVER_URL,
        transport="streamable_http",
        oauth_server_metadata={
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
        },
        oauth_client_id="synthetic-client",
        oauth_client_secret=secret,
        oauth_code_verifier="",
        oauth_state="",
        save_if_target_unchanged=lambda loaded_target, fields, expected=None: True,
    )


class TestUnreadableClientSecret:
    @pytest.fixture
    def registrations(self, monkeypatch):
        calls = []

        def register_client(metadata, redirect_uri):
            calls.append(redirect_uri)
            return {"client_id": "synthetic-new-client", "client_secret": "new-secret"}

        monkeypatch.setattr(oauth_client, "register_client", register_client)
        return calls

    def test_a_secret_that_no_longer_reads_starts_a_new_registration(
        self, integration_key, registrations
    ):
        stored = oauth_client._encode_token("synthetic-secret")
        connector = _oauth_connector(stored)

        with override_settings(INTEGRATION_ENCRYPTION_KEY=KEY_TWO):
            oauth_client.build_authorization_url(connector, "https://app.example.com/")

        assert registrations == ["https://app.example.com/"]
        assert connector.oauth_client_id == "synthetic-new-client"
        assert connector.oauth_client_secret != stored

    def test_a_secret_that_reads_keeps_its_registration(
        self, integration_key, registrations
    ):
        stored = oauth_client._encode_token("synthetic-secret")
        connector = _oauth_connector(stored)

        oauth_client.build_authorization_url(connector, "https://app.example.com/")

        assert registrations == []
        assert connector.oauth_client_id == "synthetic-client"
        assert connector.oauth_client_secret == stored
