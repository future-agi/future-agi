"""``AGENTCC_MCP_APP_REGISTRATION_ENABLED``: whether a catalogue app's vendor may
get to know Future AGI by itself. Off unless an operator turns it on, and off it
takes nothing else away."""

import pytest

from agentcc import mcp_features
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.tests.mcp_upstream_oauth_helpers import (
    CLIENT_METADATA,
    SERVER_ID,
    FakeVendor,
    seed_config,
)
from agentcc.tests.test_connector_registers_by_itself import (  # noqa: F401
    APP,
    SETUP,
    AppVendor,
    _query,
    _servers,
    _set_up,
    _settings,
    _start,
    answers,
)
from agentcc.tests.test_connector_sign_in_mix_up import _browser

pytestmark = pytest.mark.django_db

SWITCH = "AGENTCC_MCP_APP_REGISTRATION_ENABLED"
OFF = "app_registration_off"


@pytest.fixture
def off(_settings, monkeypatch):  # noqa: F811
    monkeypatch.delenv(SWITCH)


def _set_up_own_app(client):
    return client.post(
        SETUP,
        {
            "mode": "per_user",
            "registration": "manual",
            "client_id": "our-own-app",
            "client_secret": "our-own-secret",
        },
        format="json",
    )


@pytest.mark.parametrize("deployment", ["", "US", "EU"])
def test_it_is_off_until_an_operator_turns_it_on(
    off, settings, monkeypatch, deployment
):
    settings.CLOUD_DEPLOYMENT = deployment
    assert mcp_features.app_registration_enabled() is False
    monkeypatch.setenv(SWITCH, "")
    assert mcp_features.app_registration_enabled() is False
    monkeypatch.setenv(SWITCH, "true")
    assert mcp_features.app_registration_enabled() is True
    # It is a part of signing in at a vendor, and nothing without that.
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "false")
    assert mcp_features.app_registration_enabled() is False


def test_off_nobody_is_registered_and_the_admin_reads_why(
    off,
    auth_client,
    organization,
    answers,  # noqa: F811
):
    vendor = answers(AppVendor())
    shown = auth_client.get(SETUP).json()["result"]
    assert (shown["registration"], shown[OFF]) == ("manual", True)

    refused = _set_up(auth_client)

    assert (refused.status_code, refused.json()["code"]) == (409, OFF)
    assert "Whoever runs it can turn that on" in refused.json()["detail"]
    assert vendor.requests == []
    assert _servers(organization) == {}
    assert not AgentccMCPUpstreamClient.objects.exists()


def test_on_the_page_offers_it(auth_client, answers):  # noqa: F811
    answers(AppVendor())
    shown = auth_client.get(SETUP).json()["result"]
    assert (shown["registration"], shown[OFF]) == ("dcr", False)


def test_off_the_organizations_own_app_works(off, auth_client, answers):  # noqa: F811
    answers(AppVendor(auth_methods=["client_secret_post"]))
    saved = _set_up_own_app(auth_client)
    assert saved.status_code == 201, saved.json()
    assert _query(_start(auth_client))["client_id"] == "our-own-app"


def test_off_a_server_added_by_its_address_signs_in_as_before(
    off,
    auth_client,
    organization,
    answers,  # noqa: F811
):
    seed_config(organization)
    answers(FakeVendor())
    assert _query(_start(auth_client, SERVER_ID))["client_id"] == CLIENT_METADATA


def test_switched_off_again_accounts_go_on_and_no_new_one_is_added(
    auth_client,
    organization,
    user,
    answers,  # noqa: F811
    monkeypatch,
):
    vendor = answers(AppVendor(expires_in=60))
    assert _set_up(auth_client).status_code == 201
    started = _start(auth_client)
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    page = _browser(started).get(
        "/agentcc/mcp/connect/callback/",
        {"code": code, "state": state, "iss": vendor.issuer},
    )
    assert page.status_code == 200

    monkeypatch.delenv(SWITCH)

    refused = _start(auth_client)
    assert (refused.status_code, refused.json()["code"]) == (409, OFF)
    (row,) = auth_client.get("/agentcc/mcp/connect/").json()["result"]["connections"]
    assert row["server_id"] == APP
    assert row["start"] == {"state": "needs_admin", "reason": "org_oauth_app_required"}
    # The account that is there still gets fresh tokens.
    before = len(vendor.issued)
    answer = tokens.upstream_token(str(organization.pk), str(user.pk), APP)
    assert answer.outcome == "refreshed"
    assert answer.access.reveal() == vendor.issued[-1]["access_token"]
    assert len(vendor.issued) == before + 1
    assert AgentccMCPCredential.objects.get().status == "active"
