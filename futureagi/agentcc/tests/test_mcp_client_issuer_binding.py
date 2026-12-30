"""A client secret goes only to the vendor whose client it is.

The platform's client is found through a server's catalogue record, and a grant
keeps the issuer it came from. When the two name different vendors, no secret is
sent. The network is faked at the SSRF-guarded fetcher; every value is synthetic.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from agentcc.services import connector_k2, mcp_connect_clients, mcp_revocation
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.services.credential_manager import encrypt_token
from agentcc.tests.mcp_upstream_oauth_helpers import _response, seed_config

pytestmark = pytest.mark.django_db

CLIENT_ID = "synthetic-platform-client-id"
SECRET = "synthetic-platform-secret-not-real"
ORG_CLIENT_ID = "synthetic-org-client-id"
ORG_SECRET = "synthetic-org-secret-not-real"
GOOGLE = "https://accounts.google.com"
ELSEWHERE = "https://auth.elsewhere.example"
GMAIL = {
    "url": "https://gmailmcp.googleapis.com/mcp/v1",
    "transport": "http",
    "catalog_ref": "gmail/google-mcp@1.0.0",
    "credential": {"mode": "per_user"},
}
SLACK = {
    "url": "https://mcp.slack.com/mcp",
    "transport": "http",
    "catalog_ref": "slack/mcp@1.2.0",
    "credential": {"mode": "per_user"},
}
CUSTOM = {
    "url": "https://mcp.custom.example/mcp",
    "transport": "http",
    "credential": {"mode": "per_user"},
}


class Network:
    """Authorization servers that publish metadata, and what they were sent."""

    def __init__(self, *issuers, token=None):
        self.issuers, self.token = issuers, token
        self.posts = []

    def fetch(self, url, *, method="GET", data=None, headers=None, **_):
        if method == "POST":
            self.posts.append((url, dict(data or {}), dict(headers or {})))
            return _response(200, self.token or {})
        for issuer in self.issuers:
            if url.startswith(f"{issuer}/.well-known/"):
                return _response(
                    200,
                    {
                        "issuer": issuer,
                        "token_endpoint": f"{issuer}/token",
                        "revocation_endpoint": f"{issuer}/revoke",
                    },
                )
        return _response(404)

    @property
    def sent(self):
        return repr(self.posts)


@pytest.fixture
def network(monkeypatch):
    def use(*issuers, **more):
        fake = Network(*issuers, **more)
        monkeypatch.setattr(connect.mcp_safe_fetch, "fetch", fake.fetch)
        return fake

    return use


@pytest.fixture(autouse=True)
def _platform_client(monkeypatch):
    stem = "AGENTCC_CONNECTOR_CLIENT_GOOGLE_WORKSPACE_MCP"
    monkeypatch.setenv(f"{stem}_ID", CLIENT_ID)
    monkeypatch.setenv(f"{stem}_SECRET", SECRET)
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")


def _org_client(organization, server_id):
    return AgentccMCPCredential.objects.create(
        organization=organization,
        server_id=mcp_connect_clients.org_client_key(server_id=server_id),
        kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
        scope=AgentccMCPCredential.Scope.SHARED,
        oauth_client_id=ORG_CLIENT_ID,
        encrypted_secret=encrypt_token(ORG_SECRET),
    )


def _revoke(organization, server_id, issuer, client_id, **more):
    return mcp_revocation.revoke(
        organization,
        server_id,
        issuer,
        client_id,
        encrypt_token("synthetic-refresh"),
        encrypt_token("synthetic-access"),
        **more,
    )


# --- mcp_connect_clients.issuing ---


@pytest.mark.parametrize(
    "issuer",
    [
        GOOGLE,
        f"{GOOGLE}/",
        f"{GOOGLE}:443",
        "HTTPS://Accounts.Google.com",
        # The record's token and revocation addresses are on another host.
        "https://oauth2.googleapis.com",
    ],
)
def test_the_platform_client_resolves_where_its_record_signs_in(organization, issuer):
    client, ref = mcp_connect_clients.issuing(
        organization, "gmail", GMAIL, CLIENT_ID, issuer=issuer
    )
    assert (client.kind, client.auth) == ("platform", "client_secret_post")
    assert ref is not None and ref.reveal_secret() == SECRET


@pytest.mark.parametrize(
    "issuer",
    [
        None,
        "",
        ELSEWHERE,
        "http://accounts.google.com",
        f"{GOOGLE}:8443",
        f"{GOOGLE}.elsewhere.example",
        f"{GOOGLE}@elsewhere.example",
        "not an address",
    ],
)
def test_the_platform_client_does_not_resolve_anywhere_else(organization, issuer):
    client, ref = mcp_connect_clients.issuing(
        organization, "gmail", GMAIL, CLIENT_ID, issuer=issuer
    )
    assert (client.kind, client.confidential, ref) == ("public", False, None)


def test_a_grant_of_the_organizations_client_never_gets_the_platforms(organization):
    client, ref = mcp_connect_clients.issuing(
        organization, "gmail", GMAIL, CLIENT_ID, issuer=GOOGLE, org_only=True
    )
    assert (client.kind, ref) == ("public", None)


def test_a_server_added_by_url_resolves_the_organizations_client(organization):
    _org_client(organization, "custom")
    client, ref = mcp_connect_clients.issuing(
        organization, "custom", CUSTOM, ORG_CLIENT_ID, issuer=ELSEWHERE
    )
    assert (client.kind, client.auth) == ("org", "client_secret_basic")
    assert ref is not None and ref.reveal_secret() == ORG_SECRET


# --- mcp_connect_clients.choose ---


def _choose(organization, server_id, entry, **more):
    return mcp_connect_clients.choose(
        organization, server_id, entry, cimd=False, dcr=False, **more
    )


def test_the_chosen_client_says_whose_it_is(organization):
    chosen = _choose(organization, "gmail", GMAIL, auth_methods=None)
    assert (chosen.client_id, chosen.kind) == (CLIENT_ID, "platform")
    _org_client(organization, "gmail")
    chosen = _choose(organization, "gmail", GMAIL, auth_methods=None)
    assert (chosen.client_id, chosen.kind) == (ORG_CLIENT_ID, "org")


def test_the_platform_client_is_not_chosen_for_another_issuer(organization):
    for issuer, kind in ((GOOGLE, "platform"), (ELSEWHERE, None)):
        chosen = _choose(organization, "gmail", GMAIL, auth_methods=None, issuer=issuer)
        assert (chosen and chosen.kind) == kind


@pytest.mark.parametrize(
    "declared, advertised, method",
    [
        ("client_secret_post", None, "client_secret_post"),
        (
            "client_secret_post",
            ["client_secret_basic", "client_secret_post"],
            "client_secret_post",
        ),
        # What the server says now wins over the record.
        ("client_secret_post", ["client_secret_basic"], "client_secret_basic"),
        ("client_secret_post", ["none"], None),
        (None, None, "client_secret_basic"),
        (None, ["client_secret_post"], "client_secret_post"),
    ],
)
def test_how_a_secret_is_sent(declared, advertised, method):
    assert mcp_connect_clients.auth_method(declared, advertised) == method


def test_an_own_oauth_app_signs_in_as_its_record_declares(organization):
    _org_client(organization, "slack")
    found, client, org_only, _ = connect._sign_in_client(
        organization, "slack", SLACK, SLACK["url"], shared=False
    )
    assert (client.kind, client.auth) == ("org", "client_secret_post")
    assert org_only is True
    assert found.issuer == "https://slack.com"


# --- mcp_revocation.revoke ---


def test_a_grant_of_another_vendor_gets_no_secret_of_the_current_app(
    organization, network
):
    """The old server's issuer is the organization's own choice; the app that has
    its id now would resolve the platform's client."""
    seed_config(organization, {"gmail": GMAIL})
    vendor = network(ELSEWHERE)
    outcome = _revoke(organization, "gmail", ELSEWHERE, CLIENT_ID)
    assert outcome == mcp_revocation.Revocation("pending", "org_registration_missing")
    assert vendor.posts == []


def test_a_grant_for_another_address_gets_no_secret_of_the_current_app(
    organization, network
):
    seed_config(organization, {"gmail": GMAIL})
    vendor = network(GOOGLE)
    outcome = _revoke(
        organization,
        "gmail",
        GOOGLE,
        CLIENT_ID,
        origin="https://mcp.elsewhere.example:443",
    )
    assert outcome.outcome == "pending"
    assert vendor.posts == []


def test_the_apps_own_grant_is_revoked_with_the_platform_client(organization, network):
    seed_config(organization, {"gmail": GMAIL})
    vendor = network(GOOGLE)
    outcome = _revoke(
        organization,
        "gmail",
        GOOGLE,
        CLIENT_ID,
        origin="https://gmailmcp.googleapis.com:443",
    )
    assert outcome.outcome == "confirmed"
    ((url, form, headers),) = vendor.posts
    assert url == f"{GOOGLE}/revoke"
    assert (form["client_id"], form["client_secret"]) == (CLIENT_ID, SECRET)
    assert "Authorization" not in headers


@pytest.mark.parametrize("entry", [CUSTOM, None], ids=["by URL", "removed"])
@pytest.mark.parametrize(
    "client_id",
    ["https://app.example.test/client.json", "dcr-client-1", "forgotten-client"],
    ids=["metadata document", "registered", "public"],
)
def test_a_server_outside_the_catalogue_is_revoked_at_its_issuer(
    organization, network, entry, client_id
):
    seed_config(organization, {"custom": entry} if entry else {})
    if client_id.startswith("dcr"):
        AgentccMCPUpstreamClient.objects.create(
            issuer=ELSEWHERE,
            redirect_uri="https://app.example.test/callback",
            client_id=client_id,
        )
    vendor = network(ELSEWHERE)
    # The server may have moved since the sign-in.
    outcome = _revoke(
        organization, "custom", ELSEWHERE, client_id, origin="https://old.example:443"
    )
    assert outcome.outcome == "confirmed"
    ((url, form, headers),) = vendor.posts
    assert (url, form["client_id"]) == (f"{ELSEWHERE}/revoke", client_id)
    assert "client_secret" not in form and "Authorization" not in headers


def test_a_client_the_old_issuer_registered_is_revoked_there(organization, network):
    """Also when the id now belongs to a catalogue app, whose secret stays here
    even when the old issuer gave us the platform's public client id."""
    seed_config(organization, {"gmail": GMAIL})
    AgentccMCPUpstreamClient.objects.create(
        issuer=ELSEWHERE,
        redirect_uri="https://app.example.test/callback",
        client_id=CLIENT_ID,
    )
    vendor = network(ELSEWHERE)
    assert _revoke(organization, "gmail", ELSEWHERE, CLIENT_ID).outcome == "confirmed"
    assert len(vendor.posts) == 1
    assert SECRET not in vendor.sent
    assert "Authorization" not in vendor.sent


def test_an_own_oauth_app_is_revoked_only_where_its_record_says(organization, network):
    seed_config(organization, {"gmail": GMAIL})
    _org_client(organization, "gmail")
    vendor = network()
    outcome = _revoke(organization, "gmail", GOOGLE, ORG_CLIENT_ID, org_only=True)
    assert outcome.outcome == "confirmed"
    ((url, form, _),) = vendor.posts
    assert url == "https://oauth2.googleapis.com/revoke"
    assert form["client_secret"] == ORG_SECRET


# --- mcp_upstream_tokens._refresh ---


def _slack_grant(organization, user, **more):
    return AgentccMCPCredential.objects.create(
        organization=organization,
        server_id="slack",
        kind=AgentccMCPCredential.Kind.OAUTH,
        scope=AgentccMCPCredential.Scope.USER,
        user=user,
        origin="https://mcp.slack.com:443",
        encrypted_secret=encrypt_token("synthetic-access"),
        encrypted_refresh=encrypt_token("synthetic-refresh"),
        token_expires_at=timezone.now() + timedelta(seconds=30),
        **{
            "oauth_issuer": "https://slack.com",
            "oauth_client_id": ORG_CLIENT_ID,
            "oauth_resource": "",
            "oauth_org_only": True,
            **more,
        },
    )


def test_a_vendors_own_token_type_is_taken_at_a_refresh(organization, user, network):
    """Slack answers ``user``, takes the secret in the form, and publishes no
    metadata at its issuer."""
    seed_config(organization, {"slack": SLACK})
    _org_client(organization, "slack")
    vendor = network(token={"access_token": "synthetic-next", "token_type": "user"})
    row = _slack_grant(organization, user)
    result = tokens._refresh(row, SLACK["url"])
    assert result.tokens.access.reveal() == "synthetic-next"
    ((url, form, headers),) = vendor.posts
    assert url == "https://slack.com/api/oauth.v2.user.access"
    assert form["client_secret"] == ORG_SECRET
    assert "Authorization" not in headers


def test_an_own_oauth_app_is_not_refreshed_with_another_issuers_grant(
    organization, user, network
):
    seed_config(organization, {"slack": SLACK})
    _org_client(organization, "slack")
    vendor = network(ELSEWHERE, token={"access_token": "x", "token_type": "user"})
    row = _slack_grant(organization, user, oauth_issuer=ELSEWHERE)
    assert tokens._refresh(row, SLACK["url"]) is None
    assert vendor.posts == []


def test_any_other_server_must_answer_a_bearer_token(organization, user, network):
    seed_config(organization, {"slack": CUSTOM})
    network(ELSEWHERE, token={"access_token": "x", "token_type": "user"})
    row = _slack_grant(
        organization,
        user,
        oauth_issuer=ELSEWHERE,
        oauth_org_only=False,
        oauth_client_id="public-client",
    )
    result = tokens._refresh(row, CUSTOM["url"])
    assert result.tokens is None and result.terminal is False


def test_a_record_with_url_variables_is_compared_as_it_is_used(monkeypatch):
    record = {
        "auth": {
            "oauth2": {
                "authorizeUrl": "https://{site}.vendor.example/authorize",
                "tokenUrl": "https://{site}.vendor.example/token",
                "urlVariables": {"site": {"pattern": "[a-z]+"}},
            }
        }
    }
    monkeypatch.setattr(
        "agentcc.services.connector_catalog_oauth.provider_record", lambda entry: record
    )
    entry = {"url_variables": {"site": "acme"}}
    assert mcp_connect_clients.signs_in_at(entry, "https://acme.vendor.example")
    assert not mcp_connect_clients.signs_in_at(entry, "https://other.vendor.example")
    assert not mcp_connect_clients.signs_in_at({}, "https://acme.vendor.example")


def test_the_platform_client_starts_a_served_apps_sign_in(organization, monkeypatch):
    """The code exchange compares the kind recorded here with the issuing client's."""
    monkeypatch.setattr(connector_k2, "pilot", lambda entry: PILOT)
    monkeypatch.setattr(connector_k2, "gateway_serves", lambda entry: True)
    monkeypatch.setattr(connector_k2, "admits_platform", lambda entry: True)
    _, client = connector_k2.sign_in(organization, "gmail", GMAIL)
    issued, _ = mcp_connect_clients.issuing(
        organization, "gmail", GMAIL, client.client_id, issuer=GOOGLE
    )
    assert client.kind == issued.kind == "platform"


PILOT = SimpleNamespace(
    app_id="gmail",
    client_group="google-workspace-mcp",
    issuer=GOOGLE,
    authorize_url=f"{GOOGLE}/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    revocation_url="",
    scopes=(),
    authorize_params=(),
)
