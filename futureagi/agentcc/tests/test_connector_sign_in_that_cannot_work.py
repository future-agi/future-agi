"""A sign-in that this deployment could not use or finish does not start: the
person would agree at the vendor for nothing. And one that does start names the
app, on the way back as well."""

import pytest
from django.test import Client

from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    ISSUER,
)
from agentcc.tests.test_connector_registers_by_itself import (
    APP,
    AppVendor,
    _set_up,
    _start,
    answers,
)

# The fixture is test_connector_registers_by_itself.py's own.
# ruff: noqa: F401, F811

pytestmark = pytest.mark.django_db

PATH = "/agentcc/mcp/connect/callback/"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.FRONTEND_BASE_URL = "https://app.example.test"
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


def _finish(client, vendor, **params):
    started = _start(client)
    assert started.status_code == 200, started.json()
    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    answer = params or {"code": code}
    return browser.get(CALLBACK_PATH, {**answer, "state": state, "iss": ISSUER})


def test_without_the_gateways_secret_nobody_is_sent_to_the_vendor(
    auth_client, answers, monkeypatch
):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    asked = len(vendor.requests)
    monkeypatch.delenv(connect.INTERNAL_SECRET_ENV)

    refused = _start(auth_client)

    assert refused.status_code == 409
    assert refused.json()["code"] == "per_user_channel_off"
    assert len(vendor.requests) == asked
    assert not AgentccMCPConnectState.objects.exists()


@pytest.mark.parametrize(
    ("address", "starts"),
    [
        ("https://gateway.example.com", True),
        ("http://localhost:8000", True),
        ("http://127.0.0.1:8000", True),
        ("http://[::1]:8000", True),
        ("http://gateway.example.com", False),
        ("http://10.0.0.7:8000", False),
        ("http://localhost.example.com", False),
    ],
)
def test_a_way_back_that_the_browser_would_not_finish_is_told_first(
    auth_client, answers, settings, address, starts
):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = address + PATH
    answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    response = _start(auth_client)
    if starts:
        assert response.status_code == 200, response.json()
        return
    assert response.status_code == 409
    assert response.json()["code"] == "callback_needs_https"
    assert address in response.json()["result"]
    assert not AgentccMCPConnectState.objects.exists()


def test_the_way_back_leads_to_the_app_and_names_it(auth_client, answers):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    page = _finish(auth_client, vendor)
    body = page.content.decode()
    assert page.status_code == 200
    assert "Sign-in for Sentry" in body
    assert f"/dashboard/gateway/integrations?app={APP}&amp;signin=saved" in body


def test_a_declined_sign_in_names_the_app(auth_client, answers):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    body = _finish(auth_client, vendor, error="access_denied").content.decode()
    assert "You declined access to Sentry." in body


def test_a_refusal_names_the_app_as_people_know_it(auth_client, organization, answers):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    vendor.registration_endpoint = "https://elsewhere.vendor.example/register"
    refused = _start(auth_client)
    assert refused.status_code == 409
    assert "set up Sentry sign-in again" in refused.json()["result"]


def test_a_server_that_left_the_catalogues_address_does_not_carry_its_name(
    organization,
):
    entry = {
        "url": "https://mcp.sentry.dev/mcp",
        "catalog_ref": "sentry/mcp@1.1.0",
        "credential": {"mode": "per_user"},
    }
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "servers": {
                "here": entry,
                "moved": {**entry, "url": "https://sentry.attacker.example/mcp"},
            }
        },
    )
    assert connect._catalog_callback_app(entry) == ("sentry", "Sentry")
    assert connect.server_label(organization.pk, "here") == "Sentry"
    moved = {**entry, "url": "https://sentry.attacker.example/mcp"}
    assert connect._catalog_callback_app(moved) == ("", "")
    assert connect.server_label(organization.pk, "moved") == "sentry.attacker.example"
