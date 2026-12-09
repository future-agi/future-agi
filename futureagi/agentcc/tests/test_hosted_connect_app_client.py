"""Hosted connect: the client an end user's vendor sees is the app's own.

An end user's sign-in (hosted connect) never uses Future AGI's shared client
metadata document or registered client. It uses the organization's own
app's: named for the app alone, with the app's logo (else its mark) and,
from its profile, its website, terms and privacy pages (never a return
origin or a host of ours), a software statement naming Future AGI as the publisher (so a vendor can say
"via Future AGI" beside the name), the scopes the sign-in asks for, and the
neutral redirect URI
``/connect/callback/`` (served by the same view as the old callback). One
registered client per issuer and organization, registered again when the
app is renamed or its profile changes. The success page may name the account connected, masked,
from the token response's ID token; a declined end user may try again while
the link can still go on. The vendor is ``FakeVendor``; each test is one
property.
"""

import base64
import json
import re
import secrets
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone
from django.utils.crypto import salted_hmac

from accounts.models import Organization
from agentcc.models.hosted_connect import AgentccEndUserConnectLink
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.services import gateway_client, hosted_connect
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CONSOLE,
    INTERNAL_SECRET,
    ISSUER,
    SERVER_ID,
    FakeVendor,
    _response,
    seed_config,
)
from agentcc.tests.test_hosted_connect_app_profile import b64, png
from agentcc.tests.test_hosted_connect_end_user_oauth import (
    EXTERNAL,
    _confirm,
    _continue,
    _opened,
)
from agentcc.tests.test_hosted_connect_end_users import (
    PREVIEW_ENV,
    _key_client,
    _register_return_origin,
)
from agentcc.views.hosted_connect_client import MONO_COLOURS

pytestmark = pytest.mark.django_db

API = "https://api.example.test"
HOSTED_CALLBACK = API + "/connect/callback/"
APP = "Acme Travel"
WEBSITE = "https://acme-travel.example"
TERMS = "https://acme-travel.example/terms"
PRIVACY = "https://acme-travel.example/privacy"
LOGO = png()


class OidcVendor(FakeVendor):
    """A vendor whose authorization-code token response also carries an ID
    token (``alg: none``), with the claims ``claims`` returns for the client
    that exchanged the code."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.claims = lambda client_id: {
            "iss": ISSUER,
            "aud": client_id,
            "sub": "subject-a",
            "email": "subject-a@example.test",
        }
        self.raw_id_token = None
        self._client_id = None

    def _token(self, form):
        self._client_id = form.get("client_id")
        return super()._token(form)

    def _issue(self):
        super()._issue()
        tokens = self.issued[-1]
        if self.raw_id_token is not None:
            tokens["id_token"] = self.raw_id_token
        elif self.claims is not None:
            tokens["id_token"] = id_token(self.claims(self._client_id))
        return _response(200, tokens)


def _b64(value: dict) -> str:
    raw = json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def id_token(claims: dict) -> str:
    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}."


def _unb64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def statement_claims(statement: str) -> dict:
    """The claims of a software statement, once it is checked to be a
    compact HS256 JWS MACed with the statement's own key."""
    header, claims, mac = statement.split(".")
    assert json.loads(_unb64(header)) == {"alg": "HS256", "typ": "JWT"}
    expected = salted_hmac(
        connect._SOFTWARE_STATEMENT_SALT, f"{header}.{claims}", algorithm="sha256"
    ).digest()
    assert _unb64(mac) == expected
    return json.loads(_unb64(claims))


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch, organization):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(PREVIEW_ENV, "true")
    _register_return_origin(organization)
    Organization.objects.filter(pk=organization.pk).update(name=APP, display_name=APP)
    organization.refresh_from_db()


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


@pytest.fixture
def backend(organization, user, config):
    return _key_client(organization, user)


def _vendor_fixture(**kwargs):
    fake = OidcVendor(**kwargs)
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        yield fake


@pytest.fixture
def cimd_vendor():
    yield from _vendor_fixture()


@pytest.fixture
def dcr_vendor(organization):
    AgentccMCPRegistrationHost.objects.create(
        organization=organization, server_id=SERVER_ID, host="auth.vendor.example"
    )
    yield from _vendor_fixture(cimd=False, dcr=True)


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _started(backend, organization):
    """An opened, confirmed link continued to the vendor: (browser, link,
    the authorize URL's query)."""
    browser, link = _opened(backend, organization)
    assert _confirm(backend, link).status_code == 200
    started = _continue(browser, organization, link)
    assert started.status_code == 302, started.content
    return browser, link, started["Location"]


def _cookies(browser):
    return {name: morsel.value for name, morsel in browser.cookies.items()}


def _complete(browser, vendor, location, **params):
    """The vendor's sign-in, then the callback's service call in the
    browser, for the ``CompleteResult`` the page draws."""
    code, state = vendor.authorize(location)
    query = {"code": code, "state": state, "iss": ISSUER}
    query.update(params)
    if "error" in params:
        query.pop("code")
    return connect.complete(query, _cookies(browser))


# --- The app's client name ------------------------------------------------------


def test_the_app_client_is_named_for_the_app_alone(organization):
    assert connect.app_client_name(organization) == "Acme Travel"


def test_a_long_app_name_is_trimmed_so_the_client_name_fits_100(organization):
    organization.display_name = "A" * 140
    assert connect.app_client_name(organization) == "A" * 100


def test_a_nameless_app_is_named_future_agi(organization):
    organization.display_name = " "
    organization.name = ""
    assert connect.app_client_name(organization) == "Future AGI"


def test_the_display_name_wins_over_the_name(organization):
    organization.display_name = "Shown  Name"
    organization.name = "legal-name"
    assert connect.app_client_name(organization) == "Shown Name"


def test_the_software_statement_names_future_agi_as_the_publisher(organization):
    statement = connect.app_software_statement(organization)

    assert statement_claims(statement) == {
        "iss": "Future AGI",
        "software_id": connect.app_software_id(organization),
        "client_name": "Acme Travel",
    }
    with _later():
        assert connect.app_software_statement(organization) == statement


def test_the_software_statement_names_a_nameless_app_future_agi(organization):
    organization.display_name = ""
    organization.name = ""

    claims = statement_claims(connect.app_software_statement(organization))

    assert claims["client_name"] == "Future AGI"


def test_each_organization_has_its_own_software_id(organization):
    other = Organization.objects.create(name="Other App")
    ours = connect.app_software_id(organization)

    assert ours != connect.app_software_id(other)
    organization.display_name = "Renamed"
    assert connect.app_software_id(organization) == ours


# --- The metadata document (CIMD) -------------------------------------------------


def test_an_end_users_sign_in_names_the_apps_own_document_and_the_neutral_callback(
    organization, backend, cimd_vendor
):
    _, _, location = _started(backend, organization)

    query = _query(location)
    assert query["redirect_uri"] == HOSTED_CALLBACK
    assert re.fullmatch(
        re.escape(API) + r"/connect/clients/[^/]+\.json", query["client_id"]
    )
    row = AgentccMCPConnectState.objects.get()
    assert row.redirect_uri == HOSTED_CALLBACK
    assert row.client_id == query["client_id"] and row.client_kind == "cimd"


def test_the_apps_document_names_the_app_its_mark_scope_and_callback(
    organization, backend, cimd_vendor
):
    _, _, location = _started(backend, organization)
    client_id = _query(location)["client_id"]

    response = Client().get(urlsplit(client_id).path)

    assert response.status_code == 200
    document = response.json()
    assert document["client_id"] == client_id
    assert document["client_name"] == "Acme Travel"
    # No website set: no client_uri, though the app registered a return origin.
    assert "client_uri" not in document
    assert statement_claims(document["software_statement"]) == {
        "iss": "Future AGI",
        "software_id": document["software_id"],
        "client_name": "Acme Travel",
    }
    assert "policy_uri" not in document and "tos_uri" not in document
    assert document["redirect_uris"] == [HOSTED_CALLBACK]
    assert document["scope"] == "mcp"
    assert document["token_endpoint_auth_method"] == "none"
    assert re.fullmatch(
        re.escape(API) + r"/connect/app-mark/[^/]+\.svg", document["logo_uri"]
    )


def test_the_apps_document_follows_a_rename_without_a_new_client_id(organization):
    url = connect.app_client_metadata_url(organization, ("mcp",))
    Organization.objects.filter(pk=organization.pk).update(display_name="Renamed")

    document = Client().get(urlsplit(url).path).json()

    assert document["client_id"] == url
    assert document["client_name"] == "Renamed"
    assert statement_claims(document["software_statement"])["client_name"] == (
        "Renamed"
    )


def test_an_app_with_no_website_publishes_no_client_uri(organization):
    assert hosted_connect.return_origins(organization)
    assert "client_uri" not in connect.app_client_metadata(organization)
    _register_return_origin(organization, origins=())
    assert "client_uri" not in connect.app_client_metadata(organization)


def test_the_apps_document_names_its_website_logo_terms_and_privacy(
    organization, backend, cimd_vendor
):
    hosted_connect.set_app_profile(
        organization,
        {
            "website": WEBSITE,
            "logo_png": b64(LOGO),
            "terms_url": TERMS,
            "privacy_url": PRIVACY,
        },
    )
    _, _, location = _started(backend, organization)

    document = Client().get(urlsplit(_query(location)["client_id"]).path).json()

    assert document["client_uri"] == WEBSITE
    assert document["tos_uri"] == TERMS
    assert document["policy_uri"] == PRIVACY
    assert re.fullmatch(
        re.escape(API) + r"/connect/app-logo/[^/]+\.png", document["logo_uri"]
    )
    logo = Client().get(urlsplit(document["logo_uri"]).path)
    assert logo.status_code == 200 and logo.content == LOGO


@pytest.mark.parametrize(
    "signed", ["nope", "a:b", "x" * 2000], ids=["word", "pair", "long"]
)
def test_a_document_url_we_did_not_sign_answers_404(signed):
    assert Client().get(f"/connect/clients/{signed}.json").status_code == 404


def test_a_document_for_a_deleted_organization_answers_404(organization):
    url = connect.app_client_metadata_url(organization)
    signed = urlsplit(url).path.split("/")[-1].removesuffix(".json")
    with patch.object(connect, "_organization", return_value=None):
        assert Client().get(f"/connect/clients/{signed}.json").status_code == 404


def test_a_persons_console_sign_in_keeps_future_agis_shared_document(organization):
    found = connect.Discovery(
        issuer=ISSUER,
        authorization_endpoint=ISSUER + "/authorize",
        token_endpoint=ISSUER + "/token",
        registration_endpoint="",
        revocation_endpoint="",
        cimd_supported=True,
        iss_required=True,
        resource="https://mcp.vendor.example/mcp",
        scopes=("mcp",),
    )
    seed_config(organization)
    client = connect.choose_client(organization, SERVER_ID, found)
    assert client.client_id == connect.client_metadata_url()
    assert connect._redirect_for(client, hosted=False) == CALLBACK


# --- A registered client (DCR) ----------------------------------------------------


def test_an_end_users_registration_is_the_apps_own_client(
    organization, backend, dcr_vendor
):
    _, _, location = _started(backend, organization)

    (registration,) = dcr_vendor.registrations
    assert registration["client_name"] == "Acme Travel"
    assert "client_uri" not in registration
    assert "tos_uri" not in registration and "policy_uri" not in registration
    assert registration["software_id"] == connect.app_software_id(organization)
    assert statement_claims(registration["software_statement"]) == {
        "iss": "Future AGI",
        "software_id": registration["software_id"],
        "client_name": "Acme Travel",
    }
    assert registration["redirect_uris"] == [HOSTED_CALLBACK]
    assert registration["scope"] == "mcp"
    assert registration["logo_uri"].startswith(API + "/connect/app-mark/")
    assert registration["token_endpoint_auth_method"] == "none"
    (row,) = AgentccMCPUpstreamClient.objects.all()
    assert row.app_organization_id == organization.pk
    assert row.redirect_uri == HOSTED_CALLBACK
    assert len(row.metadata_digest) == 64
    query = _query(location)
    assert query["client_id"] == row.client_id
    assert query["redirect_uri"] == HOSTED_CALLBACK


def test_an_end_users_registration_carries_the_apps_profile(
    organization, backend, dcr_vendor
):
    hosted_connect.set_app_profile(
        organization,
        {
            "website": WEBSITE,
            "logo_png": b64(LOGO),
            "terms_url": TERMS,
            "privacy_url": PRIVACY,
        },
    )

    _started(backend, organization)

    (registration,) = dcr_vendor.registrations
    assert registration["client_uri"] == WEBSITE
    assert registration["tos_uri"] == TERMS
    assert registration["policy_uri"] == PRIVACY
    assert registration["logo_uri"] == connect.app_logo_url(organization)
    assert registration["logo_uri"].startswith(API + "/connect/app-logo/")
    logo = Client().get(urlsplit(registration["logo_uri"]).path)
    assert logo.status_code == 200 and logo["Content-Type"] == "image/png"


def test_the_apps_client_connects_through_the_neutral_callback(
    organization, backend, dcr_vendor
):
    browser, _, location = _started(backend, organization)
    code, state = dcr_vendor.authorize(location)

    done = browser.get(
        "/connect/callback/", {"code": code, "state": state, "iss": ISSUER}
    )

    assert done.status_code == 200, done.content
    (row,) = AgentccMCPCredential.objects.filter(scope="end_user")
    assert row.oauth_client_id == AgentccMCPUpstreamClient.objects.get().client_id
    # The vendor checked the exchange named the authorize request's redirect URI.
    assert dcr_vendor.issued


def test_the_apps_client_is_registered_once_per_issuer_and_organization(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    _started(backend, organization)

    assert len(dcr_vendor.registrations) == 1
    assert AgentccMCPUpstreamClient.objects.count() == 1


def test_another_organization_registers_its_own_client(
    organization, config, dcr_vendor
):
    other = Organization.objects.create(name="Other App")
    seed_config(other)
    AgentccMCPRegistrationHost.objects.create(
        organization=other, server_id=SERVER_ID, host="auth.vendor.example"
    )
    found = connect.discover("https://mcp.vendor.example/mcp")

    ours = connect.choose_client(organization, SERVER_ID, found, hosted=True)
    theirs = connect.choose_client(other, SERVER_ID, found, hosted=True)

    assert ours.client_id != theirs.client_id
    names = [r["client_name"] for r in dcr_vendor.registrations]
    assert names == ["Acme Travel", "Other App"]


def test_the_shared_client_stays_separate_from_the_apps(organization, dcr_vendor):
    found = connect.discover("https://mcp.vendor.example/mcp")
    seed_config(organization)

    shared = connect._registered_client(found)
    app = connect.choose_client(organization, SERVER_ID, found, hosted=True)

    assert shared != app.client_id
    rows = {r.app_organization_id: r for r in AgentccMCPUpstreamClient.objects.all()}
    assert rows[None].redirect_uri == CALLBACK
    assert rows[None].metadata_digest == ""
    assert rows[organization.pk].redirect_uri == HOSTED_CALLBACK
    assert dcr_vendor.registrations[0]["client_name"] == connect.CLIENT_NAME
    assert "logo_uri" not in dcr_vendor.registrations[0]


def test_an_end_users_registration_needs_the_admin_confirmed_host(
    organization, backend, dcr_vendor
):
    AgentccMCPRegistrationHost.objects.all().delete()
    browser, link = _opened(backend, organization)
    _confirm(backend, link)

    response = _continue(browser, organization, link)

    assert response.status_code == 409
    assert dcr_vendor.registrations == []
    assert not AgentccMCPUpstreamClient.objects.exists()


def _age_client(minutes=11):
    AgentccMCPUpstreamClient.objects.update(
        registered_at=timezone.now() - timedelta(minutes=minutes)
    )


def test_a_renamed_app_registers_again_under_its_new_name(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    first = AgentccMCPUpstreamClient.objects.get()
    _age_client()
    Organization.objects.filter(pk=organization.pk).update(display_name="Acme Trips")

    _, _, location = _started(backend, organization)

    assert [r["client_name"] for r in dcr_vendor.registrations] == [
        "Acme Travel",
        "Acme Trips",
    ]
    statements = [
        statement_claims(r["software_statement"]) for r in dcr_vendor.registrations
    ]
    assert [c["client_name"] for c in statements] == ["Acme Travel", "Acme Trips"]
    assert {c["iss"] for c in statements} == {"Future AGI"}
    assert statements[0]["software_id"] == statements[1]["software_id"]
    (row,) = AgentccMCPUpstreamClient.objects.all()
    assert row.pk == first.pk
    assert row.client_id != first.client_id
    assert row.metadata_digest != first.metadata_digest
    assert _query(location)["client_id"] == row.client_id


@pytest.mark.parametrize(
    "change",
    [
        {"website": WEBSITE},
        {"logo_png": b64(LOGO)},
        {"terms_url": TERMS},
        {"privacy_url": PRIVACY},
    ],
    ids=["website", "logo", "terms", "privacy"],
)
def test_a_changed_profile_registers_the_app_again(
    organization, backend, dcr_vendor, change
):
    _started(backend, organization)
    first = AgentccMCPUpstreamClient.objects.get()
    _age_client()
    hosted_connect.set_app_profile(organization, change)

    _, _, location = _started(backend, organization)

    assert len(dcr_vendor.registrations) == 2
    again = dcr_vendor.registrations[1]
    assert again["client_name"] == "Acme Travel"
    assert again["software_id"] == dcr_vendor.registrations[0]["software_id"]
    assert again["logo_uri"] == connect.app_client_metadata(organization)["logo_uri"]
    (row,) = AgentccMCPUpstreamClient.objects.all()
    assert row.pk == first.pk
    assert row.client_id != first.client_id
    assert row.metadata_digest != first.metadata_digest
    assert _query(location)["client_id"] == row.client_id


def test_a_new_logo_registers_the_app_again_under_its_new_url(
    organization, backend, dcr_vendor
):
    hosted_connect.set_app_profile(organization, {"logo_png": b64(LOGO)})
    _started(backend, organization)
    _age_client()
    hosted_connect.set_app_profile(
        organization, {"logo_png": b64(png(rgb=(0x0F, 0x76, 0x6E)))}
    )

    _started(backend, organization)

    first, again = (r["logo_uri"] for r in dcr_vendor.registrations)
    assert first != again
    assert Client().get(urlsplit(first).path).status_code == 404
    assert Client().get(urlsplit(again).path).status_code == 200


def test_an_unchanged_profile_keeps_the_apps_client(organization, backend, dcr_vendor):
    hosted_connect.set_app_profile(
        organization, {"website": WEBSITE, "logo_png": b64(LOGO)}
    )
    _started(backend, organization)
    _age_client()
    hosted_connect.set_return_origins(
        organization,
        hosted_connect.return_origins(organization) + ["https://b.example"],
    )

    _started(backend, organization)

    assert len(dcr_vendor.registrations) == 1


def _later(seconds=5):
    """The clock ``seconds`` on: a later sign-in, not one in the same second."""
    now = time.time()
    return patch.object(time, "time", lambda: now + seconds)


def test_the_apps_mark_and_document_urls_stay_the_same_between_sign_ins(
    organization,
):
    mark = connect.app_mark_url(organization)
    document = connect.app_client_metadata_url(organization, ("mcp",))
    metadata = connect.app_client_metadata(organization, ("mcp",))

    with _later():
        assert connect.app_mark_url(organization) == mark
        assert connect.app_client_metadata_url(organization, ("mcp",)) == document
        assert connect.app_client_metadata(organization, ("mcp",)) == metadata


def test_an_unrenamed_app_keeps_its_client_after_the_window(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    first = AgentccMCPUpstreamClient.objects.get()
    _age_client()

    with _later():
        _, _, location = _started(backend, organization)

    assert len(dcr_vendor.registrations) == 1
    row = AgentccMCPUpstreamClient.objects.get()
    assert (row.client_id, row.metadata_digest) == (
        first.client_id,
        first.metadata_digest,
    )
    assert _query(location)["client_id"] == first.client_id


def test_a_returning_apps_cimd_client_id_is_the_same(
    organization, backend, cimd_vendor
):
    _, _, first = _started(backend, organization)

    with _later():
        _, _, again = _started(backend, organization)

    assert _query(again)["client_id"] == _query(first)["client_id"]


def test_a_rename_registers_again_at_most_once_in_the_window(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    first = AgentccMCPUpstreamClient.objects.get()
    Organization.objects.filter(pk=organization.pk).update(display_name="Acme Trips")

    _, _, location = _started(backend, organization)

    assert len(dcr_vendor.registrations) == 1
    assert _query(location)["client_id"] == first.client_id


def test_a_rename_registers_nothing_on_a_host_no_longer_confirmed(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    first = AgentccMCPUpstreamClient.objects.get()
    _age_client()
    AgentccMCPRegistrationHost.objects.update(host="elsewhere.example")
    Organization.objects.filter(pk=organization.pk).update(display_name="Acme Trips")

    _, _, location = _started(backend, organization)

    assert len(dcr_vendor.registrations) == 1
    assert _query(location)["client_id"] == first.client_id


class StatementRefusingVendor(OidcVendor):
    """A vendor that refuses any registration carrying a software statement,
    with RFC 7591's ``unapproved_software_statement``."""

    def fetch(self, url, *, method="GET", json_body=None, **kwargs):
        if (
            method == "POST"
            and url == self.registration_endpoint
            and isinstance(json_body, dict)
            and "software_statement" in json_body
        ):
            self.refused.append(json_body)
            return _response(400, {"error": "unapproved_software_statement"})
        return super().fetch(url, method=method, json_body=json_body, **kwargs)


def test_a_vendor_that_refuses_the_statement_registers_the_app_without_it(
    organization, backend
):
    AgentccMCPRegistrationHost.objects.create(
        organization=organization, server_id=SERVER_ID, host="auth.vendor.example"
    )
    vendor = StatementRefusingVendor(cimd=False, dcr=True)
    vendor.refused = []
    with patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch):
        _, _, location = _started(backend, organization)
        _started(backend, organization)

    assert len(vendor.refused) == 1
    (registration,) = vendor.registrations
    assert registration["client_name"] == "Acme Travel"
    assert "software_statement" not in registration
    (row,) = AgentccMCPUpstreamClient.objects.all()
    assert _query(location)["client_id"] == row.client_id


def test_another_registration_error_is_not_asked_again(organization, dcr_vendor):
    found = connect.discover("https://mcp.vendor.example/mcp")
    dcr_vendor.registration_status = 400
    metadata = connect.app_client_metadata(organization, ("mcp",))
    posts = []
    fetch = dcr_vendor.fetch

    def counted(url, **kwargs):
        if kwargs.get("method") == "POST":
            posts.append(url)
        return fetch(url, **kwargs)

    with (
        patch.object(connect.mcp_safe_fetch, "fetch", counted),
        pytest.raises(connect.ConnectRefused),
    ):
        connect._register(found, metadata)

    assert posts == [dcr_vendor.registration_endpoint]


def test_a_rename_the_vendor_does_not_register_keeps_the_known_client(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    first = AgentccMCPUpstreamClient.objects.get()
    _age_client()
    Organization.objects.filter(pk=organization.pk).update(display_name="Acme Trips")
    dcr_vendor.registration_status = 503

    _, _, location = _started(backend, organization)

    assert _query(location)["client_id"] == first.client_id
    assert AgentccMCPUpstreamClient.objects.get().client_id == first.client_id


def test_an_apps_client_the_vendor_forgot_is_registered_again_as_the_apps(
    organization, backend, dcr_vendor
):
    _started(backend, organization)
    stale = AgentccMCPUpstreamClient.objects.get()
    _age_client()
    dcr_vendor.forget(stale.client_id)

    _, _, location = _started(backend, organization)

    looks = dcr_vendor.authorize_looks
    assert looks and all(look["redirect_uri"] == HOSTED_CALLBACK for look in looks)
    assert len(dcr_vendor.registrations) == 2
    assert dcr_vendor.registrations[1]["client_name"] == "Acme Travel"
    (row,) = AgentccMCPUpstreamClient.objects.all()
    assert row.app_organization_id == organization.pk
    assert row.client_id != stale.client_id
    assert _query(location)["client_id"] == row.client_id


def test_a_refusal_by_redirect_to_the_hosted_callback_counts(organization):
    state = "look-state"
    response = _response(
        302,
        headers={"Location": f"{HOSTED_CALLBACK}?error=invalid_client&state={state}"},
    )
    assert connect._look_error(response, state, HOSTED_CALLBACK) == "invalid_client"
    assert connect._look_error(response, state) is None


# --- Storage ----------------------------------------------------------------------


def test_one_shared_client_per_issuer_and_redirect(organization):
    AgentccMCPUpstreamClient.objects.create(
        issuer=ISSUER, redirect_uri=CALLBACK, client_id="a"
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        AgentccMCPUpstreamClient.objects.create(
            issuer=ISSUER, redirect_uri=CALLBACK, client_id="b"
        )


def test_one_app_client_per_issuer_redirect_and_organization(organization):
    other = Organization.objects.create(name="Other App")
    for org in (organization, other):
        AgentccMCPUpstreamClient.objects.create(
            issuer=ISSUER,
            redirect_uri=HOSTED_CALLBACK,
            client_id="a",
            app_organization=org,
        )
    AgentccMCPUpstreamClient.objects.create(
        issuer=ISSUER, redirect_uri=HOSTED_CALLBACK, client_id="shared"
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        AgentccMCPUpstreamClient.objects.create(
            issuer=ISSUER,
            redirect_uri=HOSTED_CALLBACK,
            client_id="b",
            app_organization=organization,
        )


def test_an_organizations_clients_go_with_it(organization):
    other = Organization.objects.create(name="Gone App")
    AgentccMCPUpstreamClient.objects.create(
        issuer=ISSUER,
        redirect_uri=HOSTED_CALLBACK,
        client_id="a",
        app_organization=other,
    )
    other.delete()
    assert not AgentccMCPUpstreamClient.objects.filter(client_id="a").exists()


# --- The app's mark ----------------------------------------------------------------


def _mark_path(org):
    return urlsplit(connect.app_mark_url(org)).path


def test_the_apps_mark_is_its_monogram_as_a_standalone_svg(organization):
    response = Client().get(_mark_path(organization))

    assert response.status_code == 200
    assert response["Content-Type"] == "image/svg+xml"
    assert response["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'"
    )
    assert response["X-Content-Type-Options"] == "nosniff"
    assert response["Cache-Control"] == "public, max-age=3600"
    body = response.content.decode()
    assert body.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
    assert ">AT</text>" in body
    colour = MONO_COLOURS[sum(map(ord, APP)) % len(MONO_COLOURS)]
    assert f'fill="{colour}"' in body
    assert "<script" not in body.lower() and "href" not in body.lower()


def test_a_one_word_app_shows_one_initial(organization):
    Organization.objects.filter(pk=organization.pk).update(display_name="acme")
    assert ">A</text>" in Client().get(_mark_path(organization)).content.decode()


def test_an_app_name_is_escaped_in_its_mark(organization):
    Organization.objects.filter(pk=organization.pk).update(display_name="<b> &x")
    body = Client().get(_mark_path(organization)).content.decode()
    assert "<b>" not in body


@pytest.mark.parametrize("signed", ["nope", "abc:def", "e30:xyz"])
def test_a_mark_url_we_did_not_sign_answers_404(signed):
    assert Client().get(f"/connect/app-mark/{signed}.svg").status_code == 404


def test_a_document_url_is_not_a_mark_url(organization):
    signed = (
        urlsplit(connect.app_client_metadata_url(organization))
        .path.split("/")[-1]
        .removesuffix(".json")
    )
    assert Client().get(f"/connect/app-mark/{signed}.svg").status_code == 404


def test_a_mark_url_is_not_a_document_url(organization):
    signed = _mark_path(organization).split("/")[-1].removesuffix(".svg")
    assert Client().get(f"/connect/clients/{signed}.json").status_code == 404


# --- The account connected -----------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "masked"),
    [
        ("subject-a@example.test", "s***@example.test"),
        ("someone", "s***"),
        ("x", "x***"),
        ("", ""),
        (None, ""),
        (42, ""),
        ("a" * 65, ""),
        ("a b@example.test", ""),
        ("bad\x00name", ""),
        ("@example.test", ""),
        ("user@", ""),
    ],
)
def test_mask_account(value, masked):
    assert connect.mask_account(value) == masked


def test_a_connected_end_user_is_told_the_account_masked(
    organization, backend, cimd_vendor
):
    browser, _, location = _started(backend, organization)

    result = _complete(browser, cimd_vendor, location)

    assert result.ok, result.reason
    assert result.end_user_account == "s***@example.test"


def test_the_account_is_never_stored_or_logged(organization, backend, cimd_vendor):
    from structlog.testing import capture_logs

    browser, _, location = _started(backend, organization)
    with capture_logs() as logs:
        result = _complete(browser, cimd_vendor, location)

    assert result.ok
    assert "subject-a" not in str(logs)
    row = AgentccMCPCredential.objects.get(scope="end_user")
    stored = {f.name: getattr(row, f.name) for f in row._meta.concrete_fields}
    assert "subject-a" not in str(stored)


def _row(client_id="client-1"):
    return SimpleNamespace(issuer=ISSUER, client_id=client_id)


def _tokens(token):
    return connect._Tokens(
        access=connect.Sealed("at"),
        refresh=None,
        expires_at=None,
        scopes=(),
        id_token=connect.Sealed(token) if token is not None else None,
    )


@pytest.mark.parametrize(
    ("claims", "shown"),
    [
        ({"iss": ISSUER, "aud": "client-1", "email": "jo@x.test"}, "j***@x.test"),
        ({"iss": ISSUER + "/", "aud": "client-1", "email": "jo@x.test"}, "j***@x.test"),
        (
            {"iss": ISSUER, "aud": ["other", "client-1"], "email": "jo@x.test"},
            "j***@x.test",
        ),
        ({"iss": ISSUER, "aud": "client-1", "preferred_username": "jo"}, "j***"),
        (
            {"iss": ISSUER, "aud": "client-1", "email": "", "preferred_username": "jo"},
            "j***",
        ),
        (
            {"iss": "https://elsewhere.test", "aud": "client-1", "email": "jo@x.test"},
            "",
        ),
        ({"iss": ISSUER, "aud": "other", "email": "jo@x.test"}, ""),
        ({"iss": ISSUER, "aud": ["other"], "email": "jo@x.test"}, ""),
        ({"aud": "client-1", "email": "jo@x.test"}, ""),
        ({"iss": ISSUER, "email": "jo@x.test"}, ""),
        ({"iss": ISSUER, "aud": "client-1"}, ""),
        ({"iss": ISSUER, "aud": "client-1", "email": ["jo@x.test"]}, ""),
    ],
)
def test_the_account_is_read_only_from_the_issuers_token_for_this_client(claims, shown):
    assert connect._end_user_account(_tokens(id_token(claims)), _row()) == shown


@pytest.mark.parametrize(
    "token",
    [
        None,
        "",
        "not-a-jwt",
        "a.b",
        "a..c",
        "a.!!!.c",
        "a." + base64.urlsafe_b64encode(b"[1,2]").decode() + ".",
        "a." + base64.urlsafe_b64encode(b"not json").decode() + ".",
        "a." + "x" * (connect.MAX_ID_TOKEN_CHARS + 1) + ".",
    ],
    ids=[
        "none",
        "empty",
        "one-part",
        "two-parts",
        "empty-payload",
        "bad-base64",
        "a-list",
        "not-json",
        "too-long",
    ],
)
def test_a_malformed_id_token_shows_no_account(token):
    assert connect._end_user_account(_tokens(token), _row()) == ""


def test_a_token_response_without_an_id_token_shows_no_account(
    organization, backend, cimd_vendor
):
    cimd_vendor.claims = None
    browser, _, location = _started(backend, organization)

    result = _complete(browser, cimd_vendor, location)

    assert result.ok and result.end_user_account == ""


def test_a_garbled_id_token_still_connects(organization, backend, cimd_vendor):
    cimd_vendor.raw_id_token = "garbage"
    browser, _, location = _started(backend, organization)

    result = _complete(browser, cimd_vendor, location)

    assert result.ok and result.end_user_account == ""


def test_the_id_token_is_sealed_in_the_parsed_tokens():
    tokens = connect.parse_token_response(
        _response(
            200, {"access_token": "at", "token_type": "Bearer", "id_token": "x.y.z"}
        )
    )
    assert tokens.id_token.reveal() == "x.y.z"
    assert "x.y.z" not in repr(tokens)


# --- Trying again after declining -------------------------------------------------------


def test_a_declined_end_user_may_try_again_on_the_continue_page(
    organization, backend, cimd_vendor
):
    browser, link, location = _started(backend, organization)

    result = _complete(browser, cimd_vendor, location, error="access_denied")

    assert result.reason == "denied"
    assert result.end_user_retry == (
        f"/agentcc/hosted-connect/{organization.pk}/{link.pk}/continue/"
    )
    again = browser.post(result.end_user_retry)
    assert again.status_code == 302
    assert again["Location"].startswith(ISSUER + "/authorize?")


def test_no_retry_once_the_link_expired(organization, backend, cimd_vendor):
    browser, link, location = _started(backend, organization)
    code, state = cimd_vendor.authorize(location)
    AgentccEndUserConnectLink.objects.filter(pk=link.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )

    result = connect.complete(
        {"error": "access_denied", "state": state}, _cookies(browser)
    )

    assert result.reason == "denied" and result.end_user_retry == ""


def test_no_retry_for_a_revoked_or_spent_link(organization, backend, cimd_vendor):
    browser, link, location = _started(backend, organization)
    AgentccEndUserConnectLink.objects.filter(pk=link.pk).update(
        completed_at=timezone.now()
    )

    result = _complete(browser, cimd_vendor, location, error="access_denied")

    assert result.reason == "denied" and result.end_user_retry == ""


def test_no_retry_without_the_browser_that_opened_the_link(
    organization, backend, cimd_vendor
):
    browser, link, location = _started(backend, organization)
    code, state = cimd_vendor.authorize(location)
    cookies = {
        name: value
        for name, value in _cookies(browser).items()
        if not name.startswith("__Host-agentcc_end_user_connect_")
    }

    result = connect.complete({"error": "access_denied", "state": state}, cookies)

    assert result.reason == "denied" and result.end_user_retry == ""


def test_no_retry_for_another_failure(organization, backend, cimd_vendor):
    browser, _, location = _started(backend, organization)

    result = _complete(browser, cimd_vendor, location, iss="https://elsewhere.test")

    assert result.reason == "issuer_mismatch" and result.end_user_retry == ""


def test_the_callback_page_is_drawn_for_a_declined_end_user(
    organization, backend, cimd_vendor
):
    browser, _, location = _started(backend, organization)
    _, state = cimd_vendor.authorize(location)

    page = browser.get("/connect/callback/", {"error": "access_denied", "state": state})

    assert page.status_code == 400
    assert b"Not connected" in page.content
    assert EXTERNAL not in page.content.decode()


def test_a_document_url_too_long_for_its_scopes_lists_none(organization):
    scopes = tuple(secrets.token_hex(16) for _ in range(100))

    url = connect.app_client_metadata_url(organization, scopes)

    document = Client().get(urlsplit(url).path).json()
    assert document["client_id"] == url
    assert "scope" not in document


def test_a_shared_client_stored_in_an_organizations_request_stays_shared(
    organization, dcr_vendor
):
    from tfc.middleware.workspace_context import (
        clear_workspace_context,
        set_workspace_context,
    )

    found = connect.discover("https://mcp.vendor.example/mcp")
    set_workspace_context(organization=organization)
    try:
        connect._registered_client(found)
        row = AgentccMCPUpstreamClient.objects.get()
        row.save(update_fields=["registered_at"])
    finally:
        clear_workspace_context()

    row.refresh_from_db()
    assert row.app_organization_id is None
