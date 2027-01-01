"""What the Integrations page is told of an app that people sign in to: that
the sign-in is served, what its set-up form needs, and, once it is set up,
where this person signs in and whether they have an account."""

# The fixtures are test_connector_registers_by_itself.py's own.
# ruff: noqa: F401, F811

from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace
from agentcc.models.mcp_upstream_oauth import AgentccMCPRegistrationHost
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    ISSUER,
    member,
)
from agentcc.tests.test_connector_registers_by_itself import (
    APP,
    APP_URL,
    AppVendor,
    _set_up,
    _start,
    answers,
    make_company,
)

pytestmark = pytest.mark.django_db

CATALOG = "/agentcc/connectors/catalog/"
STATUS = "/agentcc/gateways/default/mcp-status/"
MINE = "/agentcc/mcp/connect/"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


def _card(client, app=APP):
    response = client.get(f"{CATALOG}{app}/")
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _provider(client, app=APP, kind="oauth"):
    (provider,) = [
        each
        for each in _card(client, app)["providers"]
        if (each.get("credential") or {}).get("kind") == kind
    ]
    return provider


def _server(client):
    (server,) = _card(client)["servers"]
    return server


def _sign_in(client, vendor, mode=None):
    from django.test import Client

    started = client.post(
        f"{MINE}{APP}/start/", {"mode": mode} if mode else {}, format="json"
    )
    assert started.status_code == 200, started.json()
    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    return browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})


@pytest.mark.parametrize("switch", ["true", "false"])
def test_the_status_says_whether_people_can_sign_in(
    auth_client, answers, monkeypatch, switch
):
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", switch)
    features = auth_client.get(STATUS).json()["result"]["features"]
    assert features["upstream_oauth"] is (switch == "true")
    assert features["connector_oauth_callback_v2"] is True
    assert isinstance(features["k2_apps"], bool)


def test_a_sign_in_provider_brings_what_its_form_needs(auth_client):
    provider = _provider(auth_client)
    assert provider["connect"]["served"] is True
    assert set(provider["account_modes"]) == {"user", "agent"}
    assert provider["url_template"] == APP_URL
    assert provider["url_variables"] == []
    assert provider["catalog_ref"].startswith(f"{APP}/")
    # The list, which the page reads, says the same as the single card.
    listed = auth_client.get(CATALOG, {"q": APP, "limit": 200}).json()["results"]
    (app,) = [each for each in listed if each["id"] == APP]
    assert app["providers"][0]["connect"] == provider["connect"]


def test_nothing_is_said_to_be_served_while_the_sign_in_is_off(
    auth_client, monkeypatch
):
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "false")
    assert "connect" not in _provider(auth_client)


def test_without_the_catalogue_file_nothing_is_offered_and_the_page_stays(auth_client):
    from agentcc.services import connector_catalog as service

    gone = service.CatalogUnavailable("connector_catalog_unavailable", "gone")
    with patch.object(service, "load_bundle", side_effect=gone):
        assert "connect" not in _provider(auth_client)


def test_a_provider_with_a_key_is_told_as_before(auth_client):
    provider = _provider(auth_client, "stripe", "bearer")
    assert "connect" not in provider
    assert provider["account_modes"] == ["agent"]


def test_an_app_that_is_set_up_says_where_this_person_signs_in(auth_client, answers):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201

    server = _server(auth_client)
    assert server["credential_mode"] == "per_user"
    assert server["start_url"] == f"{MINE}{APP}/start/"
    assert server["server_host"] == "mcp.sentry.dev"
    # Configured is not connected: nobody has signed in.
    assert server["connected"] is False
    assert _card(auth_client)["connected"] is False
    (row,) = auth_client.get(MINE).json()["result"]["connections"]
    assert (row["server_id"], row["status"]) == (APP, None)
    assert row["start"] == {"state": "ready", "reason": "registers_by_itself"}

    _sign_in(auth_client, vendor)
    assert _server(auth_client)["connected"] is True
    assert _card(auth_client)["connected"] is True


def test_one_persons_account_is_not_anothers(
    auth_client,
    organization,
    workspace,
    answers,
    make_company,
):
    vendor = answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    _sign_in(auth_client, vendor)

    _, colleague = member(organization, workspace)
    assert _server(colleague)["connected"] is False

    _, other = make_company()
    other_card = _card(other)
    assert other_card["servers"] == []
    assert other_card["connected"] is False
    assert other.get(MINE).json()["result"]["connections"] == []
    assert _set_up(other).status_code == 201
    assert _server(other)["connected"] is False


def test_an_app_is_there_for_every_workspace_of_the_company(
    auth_client, organization, user, answers
):
    answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    second = Workspace.objects.create(
        name="Second", organization=organization, created_by=user
    )
    AgentccOrgConfig.no_workspace_objects.filter(organization=organization).update(
        workspace=second
    )
    assert _server(auth_client)["server_id"] == APP


def test_without_the_admins_yes_no_start_is_offered(auth_client, organization, answers):
    answers(AppVendor())
    assert _set_up(auth_client).status_code == 201
    AgentccMCPRegistrationHost.objects.filter(organization=organization).delete()
    assert _server(auth_client)["start_url"] is None


def test_the_organizations_one_account(auth_client, organization, workspace, answers):
    vendor = answers(AppVendor())
    assert _set_up(auth_client, mode="shared").status_code == 201
    server = _server(auth_client)
    assert (server["credential_mode"], server["accounts"]) == ("shared", [])
    assert server["connected"] is False
    assert _card(auth_client)["connected"] is False

    with patch.object(gateway_client, "get_gateway_client"):
        _sign_in(auth_client, vendor, mode="shared")
    server = _server(auth_client)
    assert server["connected"] is True
    (account,) = server["accounts"]
    assert (account["scope"], account["status"]) == ("shared", "active")
    assert account["mine"] is False
    assert _card(auth_client)["connected"] is True
    assert account["disconnect_url"] == f"{MINE}{APP}/?mode=shared"
    # Never a token, whatever the card says of the account.
    text = str(_card(auth_client))
    assert all(issued["access_token"] not in text for issued in vendor.issued)

    # A colleague uses it, and cannot end it.
    _, colleague = member(organization, workspace)
    server = _server(colleague)
    assert server["connected"] is True
    (account,) = server["accounts"]
    assert account["mine"] is False
    assert "disconnect_url" not in account
    assert colleague.delete(f"{MINE}{APP}/?mode=shared").status_code == 403
    assert _server(auth_client)["connected"] is True
