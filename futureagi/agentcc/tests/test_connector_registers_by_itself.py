"""An app whose vendor registers clients by itself (RFC 7591), from the admin's
set-up to the token the gateway gets.

The vendor is ``FakeVendor`` with a catalogue app's own addresses, answered in
place of the SSRF-guarded fetcher; no test reaches a network.
"""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client

from accounts.models import Organization
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    ISSUER,
    START,
    FakeVendor,
    _response,
    seed_config,
)

pytestmark = pytest.mark.django_db

APP = "sentry"
APP_URL = "https://mcp.sentry.dev/mcp"
HOST = "auth.vendor.example"
SETUP = f"/agentcc/connectors/apps/{APP}/oauth/"


class AppVendor(FakeVendor):
    """``FakeVendor`` at the address the catalogue has for the app."""

    def __init__(self, **kwargs):
        super().__init__(**{"cimd": False, "dcr": True, "resource": APP_URL, **kwargs})
        self.refuses_with = None

    def fetch(self, url, *, method="GET", json_body=None, **kwargs):
        if url == "https://mcp.sentry.dev/.well-known/oauth-protected-resource/mcp":
            return _response(
                200,
                {
                    "resource": self.resource,
                    "authorization_servers": [ISSUER],
                    "scopes_supported": ["org:read"],
                },
            )
        if self.refuses_with is not None and url == self.registration_endpoint:
            self.registrations.append(json_body)
            return self.refuses_with
        return super().fetch(url, method=method, json_body=json_body, **kwargs)


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


@pytest.fixture
def answers():
    """Puts a vendor in place of the network, and the gateway's pushes away."""
    patches = []

    def use(vendor):
        for each in (
            patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch),
            patch("agentcc.services.config_push.push_org_config", return_value=True),
            patch.object(connect.gateway_credentials, "purge", return_value=True),
        ):
            each.start()
            patches.append(each)
        return vendor

    yield use
    for each in reversed(patches):
        each.stop()


def _set_up(client, host=HOST, mode="per_user"):
    return client.post(
        SETUP,
        {
            "mode": mode,
            "registration": "dcr",
            "registration_host": host,
            "confirm_registration": True,
        },
        format="json",
    )


def _start(client, server_id=APP):
    return client.post(START.format(server_id), {}, format="json")


def _query(response):
    url = response.json()["result"]["authorize_url"]
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _servers(org):
    config = AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()
    return (config.mcp or {}).get("servers", {}) if config else {}


def test_from_the_set_up_to_the_token_the_gateway_gets(
    auth_client, organization, user, answers
):
    vendor = answers(AppVendor(expires_in=60))
    saved = _set_up(auth_client)
    assert saved.status_code == 201, saved.json()
    assert saved.json()["result"]["configured"] is True
    assert saved.json()["result"]["redirect_uri"] == CALLBACK
    # The vendor registered us at the save, before anybody signs in.
    assert [r["redirect_uris"] for r in vendor.registrations] == [[CALLBACK]]
    assert _servers(organization)[APP]["url"] == APP_URL

    started = _start(auth_client)
    assert started.status_code == 200, started.json()
    query = _query(started)
    assert query["client_id"] == "dcr-client-1"
    assert query["redirect_uri"] == CALLBACK
    assert query["resource"] == APP_URL
    assert query["code_challenge_method"] == "S256"

    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})

    row = AgentccMCPCredential.objects.get(organization=organization, server_id=APP)
    first = vendor.issued[0]
    assert (row.scope, row.user_id) == ("user", user.pk)
    assert first["access_token"] not in f"{row.encrypted_secret}{row.encrypted_refresh}"
    # Close to its end, the token is turned: the vendor takes each once.
    answer = tokens.upstream_token(str(organization.pk), str(user.pk), APP)
    assert answer.outcome == "refreshed"
    assert answer.access.reveal() == vendor.issued[1]["access_token"]
    assert len(vendor.registrations) == 1


def test_a_second_company_uses_the_client_only_after_its_own_admins_yes(
    auth_client, organization, answers, make_company
):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201

    other, other_client = make_company()
    # Somebody adds a server that names the same vendor, without a set-up.
    seed_config(
        other,
        {
            APP: {
                "url": APP_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
            }
        },
    )
    refused = _start(other_client)
    assert refused.status_code == 409
    assert refused.json()["code"] == "registration_host_changed"

    AgentccOrgConfig.no_workspace_objects.filter(organization=other).delete()
    assert _set_up(other_client).status_code == 201
    assert _query(_start(other_client))["client_id"] == "dcr-client-1"
    # One client for the vendor, whatever the number of companies.
    assert len(vendor.registrations) == 1


@pytest.mark.parametrize(
    "answer",
    [
        _response(403, raw=b"Forbidden"),
        _response(400, {"error": "invalid_client_metadata"}),
        _response(201, {"client_id": "c", "token_endpoint_auth_method": "other"}),
        _response(201, {"client_id": "a\u0000b"}),
        _response(201, {"client_id": "a\ud800b"}),
        _response(201, {"client_id": "c", "client_secret": "a\ud800b"}),
    ],
    ids=[
        "approved-clients-only",
        "refused",
        "wants-a-secret",
        "zero byte",
        "broken character",
        "broken secret",
    ],
)
def test_a_vendor_that_does_not_register_us_tells_the_admin_and_leaves_nothing(
    auth_client, organization, answers, answer
):
    vendor = answers(AppVendor())
    vendor.refuses_with = answer
    refused = _set_up(auth_client)
    assert refused.status_code == 502
    assert refused.json()["code"] == "oauth_client_unavailable"
    assert _servers(organization) == {}
    assert not AgentccMCPRegistrationHost.objects.exists()
    assert not AgentccMCPUpstreamClient.objects.exists()


@pytest.mark.parametrize("confirmed", ["reg.vendor.example", f"{HOST}:8443"])
def test_nothing_is_registered_at_an_address_nobody_confirmed(
    auth_client, organization, answers, confirmed
):
    vendor = answers(AppVendor())
    refused = _set_up(auth_client, host=confirmed)
    assert refused.status_code == 409
    assert refused.json()["code"] == "registration_host_changed"
    assert vendor.registrations == []
    assert _servers(organization) == {}


def test_the_yes_goes_with_the_app(auth_client, organization, answers):
    answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    assert AgentccMCPRegistrationHost.objects.filter(organization=organization).exists()
    removed = auth_client.post(
        "/agentcc/gateways/default/remove-mcp-server/",
        {"server_id": APP},
        format="json",
    )
    assert removed.status_code == 200, removed.json()
    assert not AgentccMCPRegistrationHost.objects.exists()


@pytest.mark.parametrize(
    ("callback", "document"),
    [
        (CALLBACK.replace("api.example.test", "api.example.com"), True),
        ("http://localhost:8000/agentcc/mcp/connect/callback/", False),
        ("https://10.0.0.7/agentcc/mcp/connect/callback/", False),
        ("https://gateway.internal/agentcc/mcp/connect/callback/", False),
        ("https://gateway/agentcc/mcp/connect/callback/", False),
    ],
)
def test_our_document_is_named_only_where_a_vendor_can_read_it(
    auth_client, organization, answers, settings, callback, document
):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = callback
    vendor = answers(AppVendor(cimd=True))
    assert _set_up(auth_client).status_code == 201
    client_id = _query(_start(auth_client))["client_id"]
    assert (client_id == connect.client_metadata_url()) is document
    assert len(vendor.registrations) == (0 if document else 1)


def test_a_document_over_plain_http_is_not_public(settings):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = (
        "http://gateway.example.com/agentcc/mcp/connect/callback/"
    )
    assert connect.client_document_is_public() is False


def test_a_server_in_the_same_network_goes_on_reading_our_document(
    auth_client, organization, answers, settings
):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = (
        "http://localhost:8000/agentcc/mcp/connect/callback/"
    )
    vendor = answers(AppVendor(cimd=True))
    # Added by its address, so no admin confirmed where a client is registered.
    seed_config(
        organization,
        {
            "own": {
                "url": APP_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
            }
        },
    )
    assert _query(_start(auth_client, "own"))["client_id"] == (
        "http://localhost:8000/agentcc/mcp/connect/client.json"
    )
    assert vendor.registrations == []


@pytest.mark.parametrize(
    ("address", "offered"),
    [("https://api.example.com", True), ("http://localhost:8000", False)],
)
def test_a_vendor_that_only_reads_our_document_works_from_a_public_address(
    auth_client, answers, settings, address, offered
):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = (
        address + "/agentcc/mcp/connect/callback/"
    )
    answers(AppVendor(cimd=True, dcr=False))
    checked = auth_client.post(f"{SETUP}discovery/", {}, format="json").json()["result"]
    assert checked["dcr_supported"] is offered
    assert checked["registration_host"] == (HOST if offered else None)
    saved = _set_up(auth_client)
    if not offered:
        assert (saved.status_code, saved.json()["code"]) == (409, "dcr_unavailable")
        return
    assert saved.status_code == 201, saved.json()
    assert _query(_start(auth_client))["client_id"] == (
        f"{address}/agentcc/mcp/connect/client.json"
    )


@pytest.mark.parametrize("status", [429, 503])
def test_a_vendor_that_is_busy_is_not_said_to_publish_nothing(
    auth_client, organization, answers, status
):
    class Busy(AppVendor):
        def fetch(self, url, **kwargs):
            if "/.well-known/" in url:
                return _response(status, raw=b"later")
            return super().fetch(url, **kwargs)

    answers(Busy())
    refused = _set_up(auth_client)
    assert (refused.status_code, refused.json()["code"]) == (502, "vendor_busy")
    assert str(status) in refused.json()["result"]
    assert _servers(organization) == {}


@pytest.fixture
def make_company():
    from agentcc.tests.test_connector_mcp_oauth_app_api import _make_org_and_client

    def make() -> tuple[Organization, object]:
        org, _, _, client = _make_org_and_client()
        return org, client

    return make
