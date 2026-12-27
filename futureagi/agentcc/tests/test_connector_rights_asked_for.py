"""A sign-in to a catalogue app asks for the rights the catalogue lists for it,
and never for everything the vendor has to give."""

import pytest

from agentcc.services import connector_catalog, gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    INTERNAL_SECRET,
    ISSUER,
    _response,
    seed_config,
)
from agentcc.tests.test_connector_registers_by_itself import (
    APP,
    APP_URL,
    AppVendor,
    _query,
    _set_up,
    _start,
    answers,
)

# The fixture is test_connector_registers_by_itself.py's own.
# ruff: noqa: F401, F811

pytestmark = pytest.mark.django_db

LISTED = ("org:read", "project:write", "team:write", "event:write", "alerts:write")


class Rights(AppVendor):
    """What the vendor says it offers: for this server, and in all."""

    def __init__(self, resource_scopes=None, issuer_scopes=None, **kwargs):
        super().__init__(**kwargs)
        self.resource_scopes, self.issuer_scopes = resource_scopes, issuer_scopes

    def fetch(self, url, **kwargs):
        if url == "https://mcp.sentry.dev/.well-known/oauth-protected-resource/mcp":
            body = {"resource": APP_URL, "authorization_servers": [ISSUER]}
            if self.resource_scopes is not None:
                body["scopes_supported"] = self.resource_scopes
            return _response(200, body)
        return super().fetch(url, **kwargs)

    def metadata(self):
        meta = super().metadata()
        if self.issuer_scopes is not None:
            meta["scopes_supported"] = self.issuer_scopes
        return meta


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_APP_REGISTRATION_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


def _asked(client, vendor):
    assert _set_up(client).status_code == 201
    started = _start(client)
    assert started.status_code == 200, started.json()
    return _query(started).get("scope", "").split()


def test_the_catalogue_lists_what_this_file_says():
    record = connector_catalog.load_bundle().providers[(APP, "mcp")]
    assert tuple(record["auth"]["oauth2"]["scopes"]) == LISTED


@pytest.mark.parametrize(
    ("resource", "issuer", "asked"),
    [
        # The vendor offers more: only the app's own are asked for.
        ([*LISTED, "org:admin", "member:write"], None, LISTED),
        # It offers less: the ones that are left.
        (["org:read", "org:admin"], None, ("org:read",)),
        # The server says nothing, its authorization server lists them all.
        (None, [*LISTED, "billing:write"], LISTED),
        ([], ["org:read", "billing:write"], ("org:read",)),
        # Nobody publishes a list: the app's own, from the vendor's documentation.
        (None, None, LISTED),
        # The whole list as one item.
        ([",".join([*LISTED, "org:admin"])], None, LISTED),
        # Staying connected is asked for where it can be had.
        ([*LISTED, "offline_access"], None, (*LISTED, "offline_access")),
        (["org:read"], ["offline_access"], ("org:read", "offline_access")),
    ],
)
def test_only_the_rights_of_the_app_are_asked_for(
    auth_client, answers, resource, issuer, asked
):
    vendor = answers(Rights(resource, issuer))
    assert tuple(_asked(auth_client, vendor)) == asked


def test_a_vendor_that_offers_none_of_them_is_told_before_anything_is_stored(
    auth_client, answers
):
    answers(Rights(["something:else"]))
    assert _set_up(auth_client).status_code == 201
    refused = _start(auth_client)
    assert refused.status_code == 502
    assert refused.json()["code"] == "scopes_not_offered"
    assert not connect.AgentccMCPConnectState.objects.exists()


def test_a_server_added_by_its_address_asks_as_before(
    auth_client, organization, answers
):
    answers(Rights(["one", "two"], ["one", "two", "three"], cimd=True))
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
    assert _query(_start(auth_client, "own"))["scope"] == "one two"
