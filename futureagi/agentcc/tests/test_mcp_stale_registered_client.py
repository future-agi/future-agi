# ruff: noqa: F811 -- pytest fixtures are imported from test_connector_mcp_oauth_app and injected by parameter name.
"""A vendor that forgot the client we registered with it (or the organization's
own app): sign-in recovers where it can, and the person never reads the
vendor's raw error.

The authorization endpoint must not redirect on an unknown client (RFC 6749
4.1.2.1), so neither the callback nor the token endpoint ever hears of it:
the person would land on the vendor's own error page. The start therefore
looks at the authorize request first, read-only, and only for a client the
vendor can be asked about; only the vendor's error code ``invalid_client`` or
``unauthorized_client`` says it forgot the client
(``test_mcp_client_refusal_structured``). Every vendor here is ``FakeVendor``.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPUpstreamClient,
)
from agentcc.services import gateway_client, mcp_safe_fetch
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK_PATH,
    INTERNAL_SECRET,
    ISSUER,
    START,
)
from agentcc.tests.test_connector_catalog import _ok
from agentcc.tests.test_connector_mcp_oauth_app import (  # noqa: F401 (fixtures)
    APP,
    ROOT,
    SECRET,
    body,
    bundle,
    drift_free,
    probe_budget,
    pushes,
    setup_oauth,
)
from agentcc.tests.test_mcp_upstream_oauth import _query

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("setup_oauth", "drift_free", "probe_budget"),
]

NO_LONGER = (
    "Slate Docs no longer recognises your organization's OAuth app. "
    "Check its client ID and secret in OAuth app setup."
)
VENDOR_TEXT = "client_id must be a registered client"


@pytest.fixture(autouse=True)
def _gateway(monkeypatch):
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setattr(
        connect.gateway_credentials, "purge", lambda *args, **kwargs: True
    )


def _signed_up(auth_client):
    """The admin saved the app with dynamic registration, confirmed."""
    _ok(auth_client.post(ROOT, body(), format="json"), 201)


def _start(auth_client):
    return auth_client.post(START.format(APP), {}, format="json")


def _only_client():
    return AgentccMCPUpstreamClient.objects.get()


def _forgotten(vendor):
    """The vendor drops the client registered a while ago."""
    stale = _only_client()
    AgentccMCPUpstreamClient.objects.filter(pk=stale.pk).update(
        registered_at=timezone.now() - timedelta(days=30)
    )
    vendor.forget(stale.client_id)
    return stale


def test_a_client_the_vendor_forgot_is_registered_again_once(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    stale = _forgotten(vendor)

    first = _start(auth_client)
    assert first.status_code == 200, first.json()
    fresh = _query(first.json()["result"]["authorize_url"])["client_id"]

    assert fresh != stale.client_id
    assert len(vendor.registrations) == 2
    # The stale row is replaced, not joined by a second one; the binding to
    # the authorization server is the same.
    row = _only_client()
    assert (row.client_id, row.issuer, row.redirect_uri) == (
        fresh,
        stale.issuer,
        stale.redirect_uri,
    )
    # A later start reuses it: nothing registers on every start.
    second = _start(auth_client)
    assert _query(second.json()["result"]["authorize_url"])["client_id"] == fresh
    assert len(vendor.registrations) == 2


def test_recovery_ends_in_a_working_sign_in(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    _forgotten(vendor)

    response = _start(auth_client)
    url = response.json()["result"]["authorize_url"]
    (name,) = [n for n in response.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser = Client()
    browser.cookies[name] = response.cookies[name].value
    code, state = vendor.authorize(url)
    landed = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})

    assert landed.status_code == 200
    assert AgentccMCPCredential.objects.filter(
        server_id=APP, status=AgentccMCPCredential.Status.ACTIVE
    ).exists()


def test_a_client_refused_again_is_not_registered_on_every_start(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    _forgotten(vendor)
    vendor.forget_all = True

    answers = [_start(auth_client) for _ in range(3)]

    # One re-registration after the first refusal, then the new client is
    # young and a further refusal is told to the person, not retried.
    assert len(vendor.registrations) == 2
    for answer in answers:
        assert (answer.status_code, answer.json()["code"]) == (
            409,
            "oauth_client_refused",
        )
        assert VENDOR_TEXT not in answer.content.decode()
    assert AgentccMCPUpstreamClient.objects.count() == 1
    assert AgentccMCPConnectState.objects.count() == 0


def test_the_look_at_the_authorize_request_stores_and_sends_nothing_else(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    vendor.checks_authorize = True
    sent = []
    real = vendor.fetch

    def spy(url, **kwargs):
        sent.append((kwargs.get("method", "GET"), url.split("?")[0]))
        return real(url, **kwargs)

    with patch.object(mcp_safe_fetch, "fetch", spy):
        assert _start(auth_client).status_code == 200

    looks = [s for s in sent if s[1] == ISSUER + "/authorize"]
    assert looks == [("GET", ISSUER + "/authorize")]
    (look,) = vendor.authorize_looks
    # Its own throwaway state, not the one the person's sign-in will carry.
    state = AgentccMCPConnectState.objects.get()
    assert look["client_id"] == _only_client().client_id
    assert look["state"]
    assert connect._hash(look["state"]) != state.state_hash


@pytest.mark.parametrize("status", [404, 500, 503, 302])
def test_a_vendor_that_cannot_say_is_signed_in_with_the_stored_client(
    auth_client, setup_oauth, status
):
    vendor = setup_oauth
    _signed_up(auth_client)
    stored = _only_client().client_id
    vendor.authorize_status = status

    response = _start(auth_client)

    assert response.status_code == 200
    assert _query(response.json()["result"]["authorize_url"])["client_id"] == stored
    assert len(vendor.registrations) == 1


def test_a_refusal_that_is_not_about_the_client_changes_nothing(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    stored = _only_client().client_id
    vendor.authorize_status = 400  # "vendor said no": no error code

    response = _start(auth_client)

    assert response.status_code == 200
    assert _query(response.json()["result"]["authorize_url"])["client_id"] == stored
    assert len(vendor.registrations) == 1


def test_an_unreachable_vendor_page_is_not_a_reason_to_register(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    vendor.checks_authorize = True
    real = vendor.fetch

    def blocked(url, **kwargs):
        if url.startswith(ISSUER + "/authorize"):
            raise mcp_safe_fetch.EgressRefused("blocked")
        return real(url, **kwargs)

    with patch.object(mcp_safe_fetch, "fetch", blocked):
        response = _start(auth_client)

    assert response.status_code == 200
    assert len(vendor.registrations) == 1


def test_a_clients_own_organization_app_is_never_replaced(auth_client, setup_oauth):
    vendor = setup_oauth
    vendor.confidential = {"synthetic-client": SECRET}
    _ok(
        auth_client.post(
            ROOT,
            body(
                registration="manual",
                client_id="synthetic-client",
                client_secret=SECRET,
            ),
            format="json",
        ),
        201,
    )
    vendor.forget("synthetic-client")

    response = _start(auth_client)

    assert (response.status_code, response.json()["code"]) == (
        409,
        "org_oauth_app_refused",
    )
    assert response.json()["message"] == NO_LONGER
    assert VENDOR_TEXT not in response.content.decode()
    # Nothing registered, no client stored, the organization's app kept.
    assert vendor.registrations == []
    assert not AgentccMCPUpstreamClient.objects.exists()
    assert AgentccMCPCredential.objects.filter(kind="oauth_client").count() == 1
    assert AgentccMCPConnectState.objects.count() == 0


def test_the_organizations_app_still_signs_in_when_the_vendor_knows_it(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    vendor.confidential = {"synthetic-client": SECRET}
    vendor.checks_authorize = True
    _ok(
        auth_client.post(
            ROOT,
            body(
                registration="manual",
                client_id="synthetic-client",
                client_secret=SECRET,
            ),
            format="json",
        ),
        201,
    )

    response = _start(auth_client)

    assert response.status_code == 200
    assert (
        _query(response.json()["result"]["authorize_url"])["client_id"]
        == "synthetic-client"
    )


def test_re_registration_goes_only_to_the_servers_own_registration_endpoint(
    auth_client, setup_oauth
):
    """Re-registering is the registration the admin confirmed when saving the
    app (``connector_mcp_oauth_app.configure``, ``registration_confirmation_
    required``): the same authorization server's registration endpoint, the
    same metadata, no new capability. It needs no second confirmation."""
    vendor = setup_oauth
    _signed_up(auth_client)
    _forgotten(vendor)
    seen = []
    real = vendor.fetch

    def spy(url, **kwargs):
        if kwargs.get("method") == "POST":
            seen.append(url)
        return real(url, **kwargs)

    with patch.object(mcp_safe_fetch, "fetch", spy):
        assert _start(auth_client).status_code == 200

    assert seen == [ISSUER + "/register"]
    assert vendor.registrations[1] == vendor.registrations[0]


# --- The callback, for a vendor that does tell the browser --------------------


@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
def test_a_callback_naming_the_client_says_so_in_plain_words(
    auth_client, setup_oauth, error
):
    vendor = setup_oauth
    _signed_up(auth_client)
    response = _start(auth_client)
    url = response.json()["result"]["authorize_url"]
    (name,) = [n for n in response.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser = Client()
    browser.cookies[name] = response.cookies[name].value
    state = _query(url)["state"]

    landed = browser.get(
        CALLBACK_PATH,
        {
            "error": error,
            "error_description": "client_id must be a registered client",
            "state": state,
            "iss": ISSUER,
        },
    )

    page = landed.content.decode()
    assert landed.status_code == 400
    assert "<h1>Sign-in did not finish</h1>" in page
    assert (
        "Slate Docs didn&#x27;t accept the OAuth app used for this sign-in. "
        "Ask an admin to check the setup."
    ) in page
    assert VENDOR_TEXT not in page and error not in page
    assert "signin=client_refused" in page
    assert vendor.codes == {}


def test_a_token_endpoint_refusing_the_client_says_so_in_plain_words(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    response = _start(auth_client)
    url = response.json()["result"]["authorize_url"]
    (name,) = [n for n in response.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser = Client()
    browser.cookies[name] = response.cookies[name].value
    code, state = vendor.authorize(url)
    vendor.forget(_query(url)["client_id"])
    real = vendor.fetch

    def refuse_token(url_, **kwargs):
        if url_ == ISSUER + "/token":
            return mcp_safe_fetch.FetchResponse(
                status=401,
                headers=__import__("urllib3").HTTPHeaderDict(),
                content=b'{"error": "invalid_client"}',
                url="",
            )
        return real(url_, **kwargs)

    with patch.object(mcp_safe_fetch, "fetch", refuse_token):
        landed = browser.get(
            CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER}
        )

    page = landed.content.decode()
    assert "<h1>Sign-in did not finish</h1>" in page
    assert (
        "Slate Docs didn&#x27;t accept the OAuth app used for this sign-in. "
        "Ask an admin to check the setup."
    ) in page
    assert "invalid_client" not in page
    assert "signin=client_refused" in page
