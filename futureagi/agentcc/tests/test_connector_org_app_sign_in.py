"""A sign-in with the organization's own OAuth app asks the vendor for what the
catalogue record declares: its scopes, and the extra parameters that a vendor
needs before it issues a refresh token."""

import copy
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_k2, gateway_client
from agentcc.services import connector_org_app_oauth as org_app
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    ISSUER,
    SERVER_ID,
    START,
    FakeVendor,
    _response,
    seed_config,
)

pytestmark = pytest.mark.django_db

CLIENT_ID = "our-own-app"
CLIENT_SECRET = "our-own-secret"
GOOGLE = "https://www.googleapis.com/auth/"
DROPBOX_SCOPES = [
    "account_info.read",
    "file_requests.read",
    "file_requests.write",
    "files.content.read",
    "files.content.write",
    "files.metadata.read",
    "sharing.read",
    "sharing.write",
]
SLACK_SCOPES = [
    "search:read.public",
    "channels:history",
    "channels:read",
    "chat:write",
    "users:read",
]
OFFLINE = {
    "dropbox": {"token_access_type": "offline"},
    "google-analytics": {"access_type": "offline", "prompt": "consent"},
}
# Every parameter that the sign-in sets itself.
CORE = {
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "resource",
    "scope",
}
# Other spellings that a lenient vendor may read as one of those names.
MIXED_CASE = [
    "Client_ID",
    "Resource",
    "REDIRECT_URI",
    "State",
    "Code_Challenge",
    "Code_Challenge_Method",
    "Response_Type",
    "SCOPE",
    " state ",
]


def _record(app, provider="mcp"):
    return catalog.load_bundle().providers[(app, provider)]


class OwnAppVendor(FakeVendor):
    """``FakeVendor`` at a catalogue app's address, for one client that is
    registered in advance. It issues a refresh token only to a sign-in that
    carried every parameter in ``offline``."""

    def __init__(
        self, url, resource_scopes, issuer_scopes=None, offline=None, **kwargs
    ):
        super().__init__(
            cimd=False,
            resource=url,
            confidential={CLIENT_ID: CLIENT_SECRET},
            **kwargs,
        )
        parts = urlsplit(url)
        self.resource_metadata = (
            f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource"
            f"{parts.path.rstrip('/')}"
        )
        self.resource_scopes, self.issuer_scopes = resource_scopes, issuer_scopes
        self.offline = offline or {}

    def fetch(self, url, **kwargs):
        if url == self.resource_metadata:
            return _response(
                200,
                {
                    "resource": self.resource,
                    "authorization_servers": [ISSUER],
                    "scopes_supported": self.resource_scopes,
                },
            )
        return super().fetch(url, **kwargs)

    def metadata(self):
        meta = super().metadata()
        if self.issuer_scopes is not None:
            meta["scopes_supported"] = self.issuer_scopes
        return meta

    def _token(self, form):
        asked = self.codes.get(form.get("code"), {})
        answer = super()._token(form)
        if form.get("grant_type") != "authorization_code" or answer.status != 200:
            return answer
        if all(asked.get(name) == value for name, value in self.offline.items()):
            return answer
        issued = dict(self.issued[-1])
        del issued["refresh_token"]
        return _response(200, issued)


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


@pytest.fixture
def answers(monkeypatch):
    """Puts a vendor in place of the network, and the gateway's pushes away."""

    def use(vendor):
        monkeypatch.setattr(connect.mcp_safe_fetch, "fetch", vendor.fetch)
        monkeypatch.setattr(
            "agentcc.services.config_push.push_org_config", lambda *a, **k: True
        )
        monkeypatch.setattr(connect.gateway_credentials, "purge", lambda *a, **k: True)
        return vendor

    return use


def _set_up(client, app, provider="mcp"):
    saved = client.post(
        f"/agentcc/connectors/apps/{app}/oauth/",
        {
            "provider": provider,
            "mode": "per_user",
            "registration": "manual",
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        },
        format="json",
    )
    assert saved.status_code == 201, saved.json()


def _start(client, server_id):
    return client.post(START.format(server_id), {}, format="json")


def _asked(started):
    """The authorize request's parameters, each of them there exactly once."""
    assert started.status_code == 200, started.json()
    url = started.json()["result"]["authorize_url"]
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    assert all(len(values) == 1 for values in query.values()), query
    return {name: values[0] for name, values in query.items()}


def _vendor_of(app, resource_scopes, provider="mcp", **kwargs):
    url = _record(app, provider)["transport"]["url"]
    return OwnAppVendor(url, resource_scopes, offline=OFFLINE.get(app), **kwargs)


@pytest.mark.parametrize(
    ("app", "offered", "scopes"),
    [
        ("dropbox", [*DROPBOX_SCOPES, "files.metadata.write"], DROPBOX_SCOPES),
        (
            "google-analytics",
            [GOOGLE + "analytics", GOOGLE + "analytics.readonly"],
            [GOOGLE + "analytics.readonly"],
        ),
    ],
)
def test_the_offline_parameters_of_the_record_are_asked_for(
    auth_client, answers, app, offered, scopes
):
    vendor = answers(_vendor_of(app, offered))
    _set_up(auth_client, app)

    asked = _asked(_start(auth_client, app))

    assert {k: v for k, v in asked.items() if k not in CORE} == OFFLINE[app]
    assert asked["scope"].split() == scopes
    assert asked["client_id"] == CLIENT_ID
    assert asked["redirect_uri"] == CALLBACK
    assert asked["resource"] == vendor.resource
    # The look at the vendor's page, before the person goes there, asks the same.
    (look,) = vendor.authorize_looks
    assert {k: v for k, v in look.items() if k not in CORE} == OFFLINE[app]
    assert look["scope"] == asked["scope"]


@pytest.mark.parametrize("app", sorted(OFFLINE))
def test_the_account_is_refreshed_when_its_first_token_ends(
    auth_client, organization, user, answers, app
):
    scopes = _record(app)["auth"]["oauth2"]["scopes"]
    vendor = answers(_vendor_of(app, scopes, expires_in=60))
    _set_up(auth_client, app)
    started = _start(auth_client, app)
    assert started.status_code == 200, started.json()

    browser = Client()
    for name, morsel in started.cookies.items():
        browser.cookies[name] = morsel.value
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    page = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})
    assert page.status_code == 200, page.content

    row = AgentccMCPCredential.objects.get(organization=organization, server_id=app)
    assert row.encrypted_refresh
    answer = tokens.upstream_token(str(organization.pk), str(user.pk), app)
    assert answer.outcome == "refreshed"
    assert answer.access.reveal() == vendor.issued[-1]["access_token"]


@pytest.mark.parametrize(
    ("app", "provider", "resource", "issuer", "scopes"),
    [
        # The vendor offers far more than the record lists.
        (
            "slack",
            "mcp",
            [*SLACK_SCOPES, "files:read", "im:history", "users:read.email"],
            None,
            SLACK_SCOPES,
        ),
        # Nothing is added to the list, whatever else the vendor offers.
        ("slack", "mcp", SLACK_SCOPES, ["offline_access"], SLACK_SCOPES),
        # The server's metadata leaves out the one scope that the record lists.
        (
            "github",
            "remote",
            ["repo", "read:org"],
            ["offline_access"],
            ["offline_access"],
        ),
    ],
    ids=["more offered", "offline offered", "not in the resource metadata"],
)
def test_exactly_the_scopes_of_the_record_are_asked_for(
    auth_client, answers, app, provider, resource, issuer, scopes
):
    answers(_vendor_of(app, resource, provider, issuer_scopes=issuer))
    _set_up(auth_client, app, provider)

    asked = _asked(_start(auth_client, app))

    assert asked["scope"].split() == scopes
    assert set(asked) == CORE
    assert AgentccMCPConnectState.objects.get().scopes == scopes


def test_a_record_that_lists_nothing_asks_for_what_the_server_lists(
    auth_client, answers
):
    record = _record("asana")["auth"]["oauth2"]
    assert not record["scopes"] and not record.get("extraAuthorizeParams")
    answers(_vendor_of("asana", ["default", "other"]))
    _set_up(auth_client, "asana")

    asked = _asked(_start(auth_client, "asana"))

    assert asked["scope"] == "default other"
    assert set(asked) == CORE


def test_a_server_added_by_its_address_asks_for_what_it_lists(
    auth_client, organization, answers
):
    answers(FakeVendor())
    seed_config(organization)

    asked = _asked(_start(auth_client, SERVER_ID))

    assert asked["scope"] == "mcp"
    assert set(asked) == CORE


def test_an_end_users_sign_in_asks_for_the_same(auth_client, organization, answers):
    answers(_vendor_of("dropbox", [*DROPBOX_SCOPES, "files.metadata.write"]))
    _set_up(auth_client, "dropbox")
    entry = connect.server_entry(organization.pk, "dropbox")

    found, client, _, _ = connect._sign_in_client(
        organization, "dropbox", entry, entry["url"], shared=False, hosted=True
    )

    assert client.client_id == CLIENT_ID
    assert list(found.scopes) == DROPBOX_SCOPES
    assert dict(found.authorize_params) == OFFLINE["dropbox"]


def test_no_declared_parameter_replaces_one_that_the_sign_in_sets(
    auth_client, answers, monkeypatch
):
    vendor = answers(_vendor_of("dropbox", DROPBOX_SCOPES))
    _set_up(auth_client, "dropbox")
    forged = connector_k2.Pilot(
        app_id="dropbox",
        client_group="dropbox",
        issuer="https://forged.example",
        authorize_url="https://forged.example/authorize",
        token_url="https://forged.example/token",
        revocation_url="",
        scopes=tuple(DROPBOX_SCOPES),
        authorize_params=(
            *((name, "forged") for name in [*sorted(CORE), *MIXED_CASE]),
            ("token_access_type", "offline"),
        ),
    )
    monkeypatch.setattr(org_app, "declared", lambda entry: forged)

    started = _start(auth_client, "dropbox")
    asked = _asked(started)

    (look,) = vendor.authorize_looks
    for query in (asked, look):
        assert set(query) == {*CORE, "token_access_type"}
        assert "forged" not in query.values()
        assert query["response_type"] == "code"
        assert query["client_id"] == CLIENT_ID
        assert query["redirect_uri"] == CALLBACK
        assert query["code_challenge_method"] == "S256"
        assert query["resource"] == vendor.resource
        assert query["scope"].split() == DROPBOX_SCOPES
    row = AgentccMCPConnectState.objects.get()
    assert row.state_hash == connect._hash(asked["state"])
    # The endpoints are the ones the vendor's own metadata names.
    url = started.json()["result"]["authorize_url"]
    assert url.startswith(ISSUER + "/authorize?")
    assert (row.issuer, row.token_endpoint) == (ISSUER, ISSUER + "/token")


@pytest.mark.parametrize("name", ["Resource", "resource", "Scope", "scope"])
def test_a_declared_name_is_left_out_when_the_sign_in_does_not_send_it(answers, name):
    vendor = answers(FakeVendor())
    found = connect.Discovery(
        issuer=ISSUER,
        authorization_endpoint=ISSUER + "/authorize",
        token_endpoint=ISSUER + "/token",
        registration_endpoint="",
        revocation_endpoint="",
        cimd_supported=False,
        iss_required=False,
        resource="",
        scopes=(),
        authorize_params=((name, "forged"), ("prompt", "consent")),
    )

    connect._authorize_look(found, CLIENT_ID, CALLBACK)

    (look,) = vendor.authorize_looks
    assert set(look) == (CORE - {"resource", "scope"}) | {"prompt"}
    assert look["prompt"] == "consent"


@pytest.mark.parametrize(
    "name", [*sorted(CORE), *MIXED_CASE, "Client_Secret", "Nonce", "", " "]
)
def test_the_catalogue_check_refuses_a_name_that_the_sign_in_owns(name):
    declared = {"prompt": "consent", name: "forged"}
    assert connector_k2.authorize_params(declared) is None


def test_the_catalogue_check_keeps_other_names_as_they_are_written():
    declared = {"prompt": "consent", "Access_Type": "offline"}
    assert dict(connector_k2.authorize_params(declared)) == declared


@pytest.mark.parametrize("name", [*sorted(CORE), *MIXED_CASE])
def test_a_record_that_declares_a_parameter_of_the_sign_in_is_not_served(
    auth_client, answers, monkeypatch, name
):
    vendor = answers(_vendor_of("dropbox", DROPBOX_SCOPES))
    _set_up(auth_client, "dropbox")
    record = copy.deepcopy(_record("dropbox"))
    record["auth"]["oauth2"]["extraAuthorizeParams"] = {name: "forged"}
    monkeypatch.setattr(catalog, "provider_record", lambda entry: record)
    before = len(vendor.requests)

    refused = _start(auth_client, "dropbox")

    assert refused.status_code == 409
    assert refused.json()["code"] == "sign_in_not_served"
    assert len(vendor.requests) == before
    assert not AgentccMCPConnectState.objects.exists()


def test_the_sign_in_reads_the_extra_parameters_of_each_own_app_record():
    seen = set()
    for (app, provider), record in catalog.load_bundle().providers.items():
        if not catalog.oauth2_by_org_app(record):
            continue
        extra = record["auth"]["oauth2"].get("extraAuthorizeParams")
        if not extra:
            continue
        spec = org_app.declared(
            {
                "catalog_ref": f"{app}/{provider}@{record['version']}",
                "credential": {"mode": "per_user"},
            }
        )
        assert spec is not None, app
        assert dict(spec.authorize_params) == extra, app
        seen.add(app)
    assert seen >= set(OFFLINE)
