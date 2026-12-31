"""Coming back to an app after leaving its vendor's consent page: quick-connect
has added the server, nobody has signed in, and the drawer's own button must
start the sign-in again, with the client that quick-connect used.

The shipped catalogue is read as it is. Every client id and secret is synthetic
and no test reaches a network.
"""

import copy
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services import (
    connector_catalog,
    connector_k2,
    gateway_client,
    mcp_revocation,
)
from agentcc.services import connector_org_app_oauth as org_app
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.services.credential_manager import encrypt_token
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    _response,
    member,
    seed_config,
)
from agentcc.views import connector_catalog as catalog_views

pytestmark = pytest.mark.django_db

CATALOG = "/agentcc/connectors/catalog/"
MINE = "/agentcc/mcp/connect/"
PLATFORM_ID = "synthetic-platform-client-id"
PLATFORM_SECRET = "synthetic-platform-secret-not-real"
ORG_ID = "synthetic-org-client-id"
ORG_SECRET = "synthetic-org-secret-not-real"
READY = {"state": "ready", "reason": "platform_oauth_app"}


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    for name in ("UPSTREAM_OAUTH", "K2_APPS"):
        monkeypatch.setenv(f"AGENTCC_MCP_{name}_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_CONNECTORS_RUNTIME_URL", "https://apps.example.test")
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gw.example.test")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    for key in list(catalog_views.os.environ):
        if key.startswith("AGENTCC_CONNECTOR_CLIENT"):
            monkeypatch.delenv(key, raising=False)
    for group in ("GOOGLE", "HUBSPOT", "DROPBOX", "GITHUB", "SLACK", "ASANA"):
        _platform_client(monkeypatch, group)


@pytest.fixture(autouse=True)
def _gateway():
    with (
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch.object(gateway_client, "get_gateway_client"),
        patch.object(connect.gateway_credentials, "purge", return_value=True),
    ):
        yield


@pytest.fixture(autouse=True)
def network():
    """The vendors: none publishes metadata, and each token or revocation
    endpoint answers what the test says."""
    fake = _Network()
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        yield fake


class _Network:
    def __init__(self):
        self.token, self.posts = {}, []

    def fetch(self, url, *, method="GET", data=None, **_):
        if method != "POST":
            return _response(404)
        self.posts.append((url, dict(data or {})))
        return _response(200, self.token)


def _platform_client(monkeypatch, group):
    stem = f"AGENTCC_CONNECTOR_CLIENT_{group}"
    monkeypatch.setenv(f"{stem}_ID", PLATFORM_ID)
    monkeypatch.setenv(f"{stem}_SECRET", PLATFORM_SECRET)


def _org_client(organization, server_id):
    AgentccMCPCredential.objects.create(
        organization=organization,
        server_id=f"server:{server_id}",
        scope=AgentccMCPCredential.Scope.SHARED,
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        oauth_client_id=ORG_ID,
        encrypted_secret=encrypt_token(ORG_SECRET),
    )


def _abandon(client, app, scope="personal"):
    """Quick-connect up to the vendor's page, and no further."""
    response = client.post(
        f"/agentcc/connectors/apps/{app}/quick-connect/",
        {"scope": scope},
        format="json",
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert (result["status"], result["server_id"]) == ("redirect", app)
    AgentccMCPConnectState.objects.all().delete()
    return result


def _start(client, app, mode=None):
    body = {"mode": mode} if mode else {}
    return client.post(f"{MINE}{app}/start/", body, format="json")


def _sent_to(response):
    """The vendor address, without its query, and the client it names."""
    assert response.status_code == 200, response.content
    url = urlsplit(response.json()["result"]["authorize_url"])
    (client_id,) = parse_qs(url.query)["client_id"]
    return f"{url.scheme}://{url.netloc}{url.path}", client_id


def _server(client, app):
    response = client.get(f"{CATALOG}{app}/")
    assert response.status_code == 200, response.content
    (server,) = response.json()["result"]["servers"]
    return server


def _rows(client):
    rows = client.get(MINE).json()["result"]["connections"]
    return {row["server_id"]: row for row in rows}


def _come_back(started, app):
    """The vendor sends the browser that started back with a code."""
    browser = Client()
    (name,) = [n for n in started.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser.cookies[name] = started.cookies[name].value
    url = started.json()["result"]["authorize_url"]
    (state,) = parse_qs(urlsplit(url).query)["state"]
    page = browser.get(CALLBACK_PATH, {"code": "synthetic-code", "state": state})
    assert page.status_code == 200, page.content
    return AgentccMCPCredential.objects.get(
        server_id=app, kind=AgentccMCPCredential.Kind.OAUTH
    )


@pytest.mark.parametrize(
    "app, vendor",
    [
        ("gmail", "https://accounts.google.com/o/oauth2/v2/auth"),
        ("google-calendar", "https://accounts.google.com/o/oauth2/v2/auth"),
        ("github", "https://github.com/login/oauth/authorize"),
        ("dropbox", "https://www.dropbox.com/oauth2/authorize"),
        ("slack", "https://slack.com/oauth/v2_user/authorize"),
    ],
)
def test_a_personal_sign_in_starts_again(
    auth_client, organization, workspace, app, vendor
):
    _abandon(auth_client, app)
    _, colleague = member(organization, workspace)

    for client in (auth_client, colleague):
        row = _rows(client)[app]
        assert (row["connected"], row["status"], row["start"]) == (False, None, READY)
        server = _server(client, app)
        assert server["credential_mode"] == "per_user"
        assert server["start_url"] == row["start_url"] == f"{MINE}{app}/start/"
        assert _sent_to(_start(client, app)) == (vendor, PLATFORM_ID)

    assert set(
        AgentccMCPConnectState.objects.values_list("client_kind", "org_only")
    ) == {("platform", False)}


@pytest.mark.parametrize(
    "app, vendor",
    [
        ("hubspot", "https://mcp.hubspot.com/oauth/authorize/user"),
        ("dropbox", "https://www.dropbox.com/oauth2/authorize"),
        ("asana", "https://app.asana.com/-/oauth_authorize"),
    ],
)
def test_the_organizations_sign_in_starts_again_for_an_admin_only(
    auth_client, organization, workspace, app, vendor
):
    assert _abandon(auth_client, app, scope="workspace")["scope"] == "workspace"

    server = _server(auth_client, app)
    assert (server["credential_mode"], server["connected"]) == ("shared", False)
    assert server["start_url"] == f"{MINE}{app}/start/"
    assert server["start"] == READY
    assert _sent_to(_start(auth_client, app, "shared")) == (vendor, PLATFORM_ID)
    configured = auth_client.get(f"/agentcc/connectors/apps/{app}/oauth/")
    assert configured.json()["result"]["configured"] is True
    assert configured.json()["result"]["mode"] == "shared"

    _, colleague = member(organization, workspace)
    server = _server(colleague, app)
    assert server["start_url"] is None
    assert "start" not in server
    refused = _start(colleague, app, "shared")
    assert (refused.status_code, refused.json()["code"]) == (403, "not_admin")


@pytest.mark.parametrize(
    "switch_off",
    [
        lambda config: config.mcp.update(enabled=False),
        lambda config: config.mcp["servers"]["hubspot"].update(enabled=False),
    ],
    ids=["mcp", "server"],
)
def test_no_start_of_the_organizations_account_while_it_is_off(
    auth_client, organization, switch_off
):
    from agentcc.models.org_config import AgentccOrgConfig

    _abandon(auth_client, "hubspot", scope="workspace")
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    switch_off(config)
    config.save(update_fields=["mcp"])
    assert _server(auth_client, "hubspot")["start_url"] is None


@pytest.mark.parametrize("app", ["gmail", "github"])
def test_the_organizations_own_client_wins(auth_client, organization, app):
    _abandon(auth_client, app)
    _org_client(organization, app)

    assert _rows(auth_client)[app]["start"] == {
        "state": "ready",
        "reason": "org_oauth_app",
    }
    _, client_id = _sent_to(_start(auth_client, app))
    assert client_id == ORG_ID
    state = AgentccMCPConnectState.objects.get()
    assert (state.client_kind, state.org_only) == ("org", True)


@pytest.mark.parametrize("app, group", [("gmail", "GOOGLE"), ("github", "GITHUB")])
def test_without_any_client_no_start_is_offered(auth_client, monkeypatch, app, group):
    _abandon(auth_client, app)
    monkeypatch.delenv(f"AGENTCC_CONNECTOR_CLIENT_{group}_ID")
    monkeypatch.delenv(f"AGENTCC_CONNECTOR_CLIENT_{group}_SECRET")

    assert _rows(auth_client)[app]["start_url"] is None
    assert _server(auth_client, app)["start_url"] is None
    refused = _start(auth_client, app)
    assert refused.status_code == 409
    assert refused.json()["code"] == "connector_oauth_org_client_required"


def test_a_platform_client_the_record_does_not_admit_is_not_offered(
    auth_client, monkeypatch
):
    _abandon(auth_client, "gmail")
    monkeypatch.setattr(connector_k2, "admits_platform", lambda entry: False)
    row = _rows(auth_client)["gmail"]
    assert row["start"] == {"state": "needs_admin", "reason": "org_oauth_app_required"}
    assert row["start_url"] is None


def test_the_platforms_secret_never_goes_to_a_host_the_organization_names(
    auth_client, organization, monkeypatch
):
    """ServiceNow's token endpoint is on the customer's own instance, so only
    the organization's own client signs in there."""
    _platform_client(monkeypatch, "SERVICENOW")
    seed_config(
        organization,
        {
            "servicenow": {
                "url": "https://acme.service-now.com/mcp",
                "transport": "http",
                "catalog_ref": "servicenow/mcp@1.0.0",
                "credential": {"mode": "per_user"},
                "url_variables": {"instanceHost": "acme.service-now.com"},
            }
        },
    )
    refused = _start(auth_client, "servicenow")
    assert refused.status_code == 409
    assert refused.json()["code"] == "connector_oauth_org_client_required"
    assert not AgentccMCPConnectState.objects.exists()

    _org_client(organization, "servicenow")
    assert _sent_to(_start(auth_client, "servicenow")) == (
        "https://acme.service-now.com/oauth_auth.do",
        ORG_ID,
    )


@pytest.mark.parametrize(
    "credential", [{"mode": "per_user"}, {"mode": "shared", "kind": "oauth"}]
)
def test_an_app_the_gateway_does_not_serve_stays_held_back(
    auth_client, organization, monkeypatch, credential
):
    records = connector_catalog.load_bundle().providers
    unserved = copy.deepcopy(records[("google-meet", "futureagi-rest")])
    del unserved["x-gateway"]
    monkeypatch.setitem(records, ("google-meet", "futureagi-rest"), unserved)
    entry = {
        "url": "https://apps.example.test/google-meet/mcp",
        "transport": "http",
        "catalog_ref": "google-meet/futureagi-rest@1.0.1",
        "credential": credential,
    }
    seed_config(organization, {"google-meet": entry})

    assert connector_k2.held_back(entry) is True
    assert _rows(auth_client) == {}
    assert _server(auth_client, "google-meet")["start_url"] is None
    mode = "shared" if credential["mode"] == "shared" else None
    refused = _start(auth_client, "google-meet", mode)
    assert (refused.status_code, refused.json()["code"]) == (409, "sign_in_not_served")


def test_which_servers_sign_in_with_a_client_registered_in_advance():
    def signs_in(credential, ref="hubspot/mcp@1.0.1"):
        return org_app.is_org_app_server({"catalog_ref": ref, "credential": credential})

    shared = {"mode": "shared", "kind": "oauth"}
    assert signs_in({"mode": "per_user"}) and signs_in(shared)
    # A stored key, no credential, and an app without one account for all.
    assert not signs_in({"mode": "shared"})
    assert not signs_in({"mode": "shared", "kind": "bearer"})
    assert not signs_in({"mode": "none"})
    assert signs_in({"mode": "per_user"}, "canva/mcp@1.0.0")
    assert not signs_in(shared, "canva/mcp@1.0.0")
    assert org_app.is_org_app_server({"credential": {"mode": "shared"}}) is False


@pytest.mark.parametrize("scope", ["personal", "workspace"])
def test_a_resumed_sign_in_is_kept_refreshed_and_revoked(
    auth_client, organization, network, scope
):
    """Asana publishes no metadata: its record declares where the platform
    client's grant is exchanged, refreshed and revoked."""
    _abandon(auth_client, "asana", scope=scope)
    network.token = {
        "access_token": "synthetic-access",
        "refresh_token": "synthetic-refresh",
        # A vendor's own token type, as Slack's.
        "token_type": "user",
        "expires_in": 3600,
    }
    mode = "shared" if scope == "workspace" else None
    row = _come_back(_start(auth_client, "asana", mode), "asana")
    assert (row.oauth_client_id, row.oauth_org_only) == (PLATFORM_ID, False)
    assert _server(auth_client, "asana")["connected"] is True

    network.token = {"access_token": "synthetic-next", "token_type": "user"}
    refreshed = tokens._refresh(row, "https://mcp.asana.com/v2/mcp")
    assert refreshed.tokens.access.reveal() == "synthetic-next"
    outcome = mcp_revocation.revoke(
        organization,
        "asana",
        row.oauth_issuer,
        row.oauth_client_id,
        row.encrypted_refresh,
        row.encrypted_secret,
        org_only=row.oauth_org_only,
        origin=row.origin,
    )
    assert outcome == mcp_revocation.Revocation("confirmed")

    token_url = "https://app.asana.com/-/oauth_token"
    assert [url for url, _ in network.posts] == [
        token_url,
        token_url,
        "https://app.asana.com/-/oauth_revoke",
    ]
    assert {form["client_secret"] for _, form in network.posts} == {PLATFORM_SECRET}


def test_a_client_the_issuer_registered_itself_keeps_the_issuers_metadata(
    auth_client, organization
):
    """The declared endpoints are for the platform's client, not for a grant
    that the same vendor gave to a client it registered for us."""
    from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient

    issuer = "https://app.asana.com"
    entry = {"catalog_ref": "asana/mcp@1.0.1", "credential": {"mode": "per_user"}}

    def declared(client_id, *, issuer=issuer, org_only=False):
        return org_app.signed_in_as_declared(
            entry, issuer, client_id, org_only=org_only
        )

    AgentccMCPUpstreamClient.objects.create(
        issuer=issuer, redirect_uri=CALLBACK, client_id="registered-by-asana"
    )
    assert declared(PLATFORM_ID) is True
    assert declared("registered-by-asana") is False
    assert declared(PLATFORM_ID, issuer="https://auth.elsewhere.example") is False
    assert declared(PLATFORM_ID, issuer=None) is False
    assert declared(ORG_ID, issuer=None, org_only=True) is True
