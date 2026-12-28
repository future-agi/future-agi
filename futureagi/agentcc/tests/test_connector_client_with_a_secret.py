"""Vendors that do not register us as we asked: with a secret, for a limited
time, not under our website, or not for this deployment's address."""

import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.utils import timezone
from structlog.testing import capture_logs

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from agentcc.services import gateway_client, mcp_connect_clients, mcp_revocation
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.services.credential_manager import decrypt_token, encrypt_token
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    ISSUER,
    _response,
)
from agentcc.tests.test_connector_registers_by_itself import (
    APP,
    AppVendor,
    _servers,
    _set_up,
    _start,
    answers,
)

# The fixture is test_connector_registers_by_itself.py's own.
# ruff: noqa: F401, F811

pytestmark = pytest.mark.django_db


class SecretVendor(AppVendor):
    """Registers every client with a secret, which it then asks for."""

    def __init__(self, method="client_secret_basic", lasts=0, **kwargs):
        super().__init__(**kwargs)
        self.method, self.lasts = method, lasts

    def fetch(self, url, *, method="GET", json_body=None, **kwargs):
        if url != self.registration_endpoint:
            return super().fetch(url, method=method, json_body=json_body, **kwargs)
        self.registrations.append(json_body)
        number = len(self.registrations)
        client_id, secret = f"client-{number}", f"test-client-secret-{number}-not-real"
        self.confidential[client_id] = secret
        answer = {
            "client_id": client_id,
            "client_secret": secret,
            "client_secret_expires_at": int(time.time()) + self.lasts
            if self.lasts
            else 0,
        }
        if self.method is not None:
            answer["token_endpoint_auth_method"] = self.method
        return _response(201, answer)


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


def _finish(client, vendor):
    started = _start(client)
    assert started.status_code == 200, started.json()
    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    return browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})


@pytest.mark.parametrize(
    ("method", "shown"),
    [
        ("client_secret_basic", "basic"),
        ("client_secret_post", "post"),
        # RFC 7591: Basic is the default of a client that has a secret.
        (None, "basic"),
    ],
)
def test_the_secret_goes_with_every_request_for_a_token(
    auth_client, organization, user, answers, method, shown
):
    vendor = answers(SecretVendor(method, expires_in=60))
    with capture_logs() as logs:
        saved = _set_up(auth_client)
        assert saved.status_code == 201, saved.json()
        page = _finish(auth_client, vendor)
        assert page.status_code == 200, page.content
        answer = tokens.upstream_token(str(organization.pk), str(user.pk), APP)
    assert answer.outcome == "refreshed"
    row = AgentccMCPCredential.objects.get(organization=organization, server_id=APP)
    outcome = mcp_revocation.revoke(
        organization,
        APP,
        row.oauth_issuer,
        row.oauth_client_id,
        row.encrypted_refresh,
        row.encrypted_secret,
    )
    assert outcome.outcome == "confirmed"
    assert vendor.client_auths == [
        ("token", shown, "client-1", True),
        ("token", shown, "client-1", True),
        ("revoke", shown, "client-1", True),
    ]

    stored = AgentccMCPUpstreamClient.objects.get()
    secret = vendor.confidential["client-1"]
    assert decrypt_token(stored.encrypted_secret) == secret
    said = f"{saved.content}{page.content}{logs}{stored!r}{vars(row)}"
    assert secret not in said and secret not in stored.encrypted_secret


def test_a_secret_is_never_stored_in_clear():
    with pytest.raises(ValidationError) as refused:
        AgentccMCPUpstreamClient.objects.create(
            issuer=ISSUER,
            redirect_uri=CALLBACK,
            client_id="c",
            encrypted_secret="test-clear-secret-not-real",
        )
    assert "test-clear-secret" not in str(refused.value)


def test_the_secret_of_one_vendors_client_is_not_used_at_another(organization):
    AgentccMCPUpstreamClient.objects.create(
        issuer=ISSUER,
        redirect_uri=CALLBACK,
        client_id="same-id",
        client_auth="client_secret_post",
        encrypted_secret=encrypt_token("test-secret-of-one-not-real"),
    )

    def issuing(issuer):
        return mcp_connect_clients.issuing(
            organization, APP, {}, "same-id", issuer=issuer
        )

    client, ref = issuing(ISSUER)
    assert (client.kind, client.auth, client.confidential) == (
        "dcr",
        "client_secret_post",
        True,
    )
    assert ref.reveal_secret() == "test-secret-of-one-not-real"
    for other in ("https://auth.other.example", None):
        client, ref = issuing(other)
        assert (client.kind, client.confidential, ref) == ("public", False, None)


def test_a_client_that_ends_is_registered_again_before_it_does(auth_client, answers):
    vendor = answers(SecretVendor(lasts=3600))
    assert _set_up(auth_client).status_code == 201
    assert _start(auth_client).status_code == 200
    assert len(vendor.registrations) == 1

    AgentccMCPUpstreamClient.objects.update(
        secret_expires_at=timezone.now() + timedelta(minutes=2),
        registered_at=timezone.now() - timedelta(hours=1),
    )
    assert _finish(auth_client, vendor).status_code == 200
    stored = AgentccMCPUpstreamClient.objects.get()
    assert stored.client_id == "client-2"
    assert decrypt_token(stored.encrypted_secret) == vendor.confidential["client-2"]
    assert stored.secret_expires_at > timezone.now() + timedelta(minutes=50)


def test_a_client_replaced_during_the_sign_in_gets_no_token(auth_client, answers):
    vendor = answers(SecretVendor())
    assert _set_up(auth_client).status_code == 201
    started = _start(auth_client)
    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    AgentccMCPUpstreamClient.objects.update(client_id="client-9")
    page = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})
    assert page.status_code == 400
    assert vendor.client_auths == []
    assert not AgentccMCPCredential.objects.filter(server_id=APP).exists()


def test_a_refused_secret_asks_the_person_to_sign_in_again(
    auth_client, organization, user, answers
):
    vendor = answers(SecretVendor(expires_in=60))
    assert _set_up(auth_client).status_code == 201
    assert _finish(auth_client, vendor).status_code == 200
    vendor.confidential["client-1"] = "test-changed-at-the-vendor-not-real"
    answer = tokens.upstream_token(str(organization.pk), str(user.pk), APP)
    assert answer.outcome == "needs_reauth"


class Particular(AppVendor):
    """Refuses a registration for one thing in it."""

    def __init__(self, objects_to, error, **kwargs):
        super().__init__(**kwargs)
        self.objects_to, self.error = objects_to, error

    def fetch(self, url, *, method="GET", json_body=None, **kwargs):
        if url == self.registration_endpoint and self.objects_to(json_body):
            self.registrations.append(json_body)
            return _response(400, self.error)
        return super().fetch(url, method=method, json_body=json_body, **kwargs)


@pytest.mark.parametrize("name", ["error", "error_code"])
def test_a_vendor_that_minds_our_website_is_asked_without_it(
    auth_client, answers, settings, name
):
    settings.FRONTEND_BASE_URL = "https://console.example.com"
    vendor = answers(
        Particular(lambda sent: "client_uri" in sent, {name: "invalid_client_metadata"})
    )
    assert _set_up(auth_client).status_code == 201
    assert [each.get("client_uri") for each in vendor.registrations] == [
        "https://console.example.com",
        None,
    ]


def test_a_console_without_https_is_not_named(auth_client, answers, settings):
    settings.FRONTEND_BASE_URL = "http://localhost:3000"
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    assert "client_uri" not in vendor.registrations[0]
    assert "client_uri" not in connect.client_metadata()


def test_a_vendor_without_public_clients_is_asked_for_one_with_a_secret(
    auth_client, answers, settings
):
    settings.FRONTEND_BASE_URL = ""
    vendor = answers(
        Particular(
            lambda sent: sent["token_endpoint_auth_method"] == "none",
            {"error": "invalid_client_metadata"},
            auth_methods=["private_key_jwt", "client_secret_post"],
        )
    )
    # This stand-in then answers a public client, which is as good.
    assert _set_up(auth_client).status_code == 201
    asked = [each["token_endpoint_auth_method"] for each in vendor.registrations]
    assert asked == ["none", "client_secret_post"]


def test_a_vendor_that_minds_the_way_back_says_which(
    auth_client, organization, answers
):
    vendor = answers(Particular(lambda sent: True, {"error": "invalid_redirect_uri"}))
    refused = _set_up(auth_client)
    assert refused.status_code == 502
    assert refused.json()["code"] == "redirect_not_accepted"
    assert CALLBACK in refused.json()["result"]
    assert len(vendor.registrations) == 1
    assert _servers(organization) == {}
