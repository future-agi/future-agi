"""Only a vendor's own word that it does not know our client registers one
again, and an issuer's client is registered again at most once a while,
whoever asks.

The client registered for us with an authorization server (DCR) is one row
for every organization signing in there. A sign-in start looks at the
authorize request first; what it reads there decides whether that row is
replaced. A page that merely mentions the client (an ``invalid_request`` about
a missing parameter, an ``invalid_scope``, free text naming ``client_id``) is
not the vendor forgetting the client: only an RFC 6749 ``error`` of
``invalid_client`` or ``unauthorized_client`` is, in a JSON body or on the
redirect back to our callback. And a re-registration, once claimed for an
issuer, is not claimed again for ``CLIENT_RETRY_AFTER``, from any organization,
whether or not the vendor answered it. Every vendor here is ``FakeVendor``.
"""

from datetime import timedelta
from urllib.parse import urlencode

import pytest
from django.utils import timezone

from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPUpstreamClient,
)
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    INTERNAL_SECRET,
    ISSUER,
    START,
    _response,
)
from agentcc.tests.test_connector_catalog import (
    _client_for,
    _ok,
    _other_org_owner,
    _seed,
)
from agentcc.tests.test_connector_mcp_oauth_app import (  # noqa: F401 (fixtures)
    APP,
    ROOT,
    body,
    bundle,
    drift_free,
    probe_budget,
    pushes,
    setup_oauth,
)
from agentcc.tests.test_mcp_upstream_oauth import _query
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("setup_oauth", "drift_free", "probe_budget"),
]

JSON = {"Content-Type": "application/json"}
HTML = {"Content-Type": "text/html; charset=utf-8"}


@pytest.fixture(autouse=True)
def _gateway(monkeypatch):
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setattr(
        connect.gateway_credentials, "purge", lambda *args, **kwargs: True
    )


@pytest.fixture
def vendor(request):
    """The one ``FakeVendor`` every request reaches (``setup_oauth``)."""
    return request.getfixturevalue("setup_oauth")


def _signed_up(auth_client):
    """The admin saved the app with dynamic registration, confirmed."""
    _ok(auth_client.post(ROOT, body(), format="json"), 201)


def _start(client):
    return client.post(START.format(APP), {}, format="json")


def _only_client():
    return AgentccMCPUpstreamClient.objects.get()


def _registered_long_ago():
    """The one stored client, registered well before any guard window."""
    row = _only_client()
    AgentccMCPUpstreamClient.objects.filter(pk=row.pk).update(
        registered_at=timezone.now() - timedelta(days=30)
    )
    return AgentccMCPUpstreamClient.objects.get(pk=row.pk)


def _registration_posts(vendor):
    return [
        r for r in vendor.requests if r[0] == "POST" and r[1] == ISSUER + "/register"
    ]


def _unchanged(vendor, before, response):
    """The sign-in went on with the stored client: nothing deleted, nothing
    registered, the row as it was."""
    assert response.status_code == 200, response.json()
    url = response.json()["result"]["authorize_url"]
    assert _query(url)["client_id"] == before.client_id
    assert len(vendor.registrations) == 1
    assert len(_registration_posts(vendor)) == 1
    row = _only_client()
    assert (row.pk, row.client_id, row.registered_at) == (
        before.pk,
        before.client_id,
        before.registered_at,
    )


def _other_organization_member():
    """A member of another organization whose admin saved the same app, so
    it signs in at the same authorization server, with the same client."""
    org, _ = _other_org_owner("Synthetic second organization")
    workspace = org.workspaces.get(is_default=True)
    _seed(org, {"enabled": True})
    admin, _ = _client_for(
        org, workspace, level=Level.OWNER, role=OrganizationRoles.OWNER
    )
    _signed_up(admin)
    member, _ = _client_for(
        org, workspace, level=Level.MEMBER, role=OrganizationRoles.MEMBER
    )
    return member


# --- (a) an invalid_request that mentions the client ------------------------


@pytest.mark.parametrize(
    "answer",
    [
        _response(
            400,
            raw=(
                b"<html><body>invalid_request: client_id must be a registered "
                b"client and redirect_uri one of its redirect URIs</body></html>"
            ),
            headers=HTML,
        ),
        _response(
            400,
            {
                "error": "invalid_request",
                "error_description": "client_id is missing or malformed",
            },
            headers=JSON,
        ),
        _response(
            401,
            raw=b"Unknown client: client not found for this client id",
            headers=HTML,
        ),
    ],
    ids=["html", "json", "free-text-401"],
)
def test_an_invalid_request_naming_the_client_deletes_and_registers_nothing(
    auth_client, vendor, answer
):
    _signed_up(auth_client)
    before = _registered_long_ago()
    vendor.authorize_answer = answer

    _unchanged(vendor, before, _start(auth_client))


# --- (b) an invalid_scope that mentions the client ----------------------------


@pytest.mark.parametrize(
    "answer",
    [
        _response(
            400,
            {
                "error": "invalid_scope",
                "error_description": "scope mcp is not allowed for this client_id",
            },
            headers=JSON,
        ),
        _response(
            400,
            raw=b"<p>invalid_scope: the client_id may not ask for mcp</p>",
            headers=HTML,
        ),
    ],
    ids=["json", "html"],
)
def test_an_invalid_scope_naming_the_client_deletes_and_registers_nothing(
    auth_client, vendor, answer
):
    _signed_up(auth_client)
    before = _registered_long_ago()
    vendor.authorize_answer = answer

    _unchanged(vendor, before, _start(auth_client))


def test_an_invalid_client_on_a_page_that_is_not_json_is_not_believed(
    auth_client, vendor
):
    """The words are the vendor's error code, but on an HTML page: free text,
    which anything on the page (a parameter echoed back) could have put there."""
    _signed_up(auth_client)
    before = _registered_long_ago()
    vendor.authorize_answer = _response(
        400, raw=b"<h1>error=invalid_client</h1>", headers=HTML
    )

    _unchanged(vendor, before, _start(auth_client))


# --- (c) a structured invalid_client: once per issuer per window -------------


def _invalid_client_json(query):
    return _response(
        401,
        {
            "error": "invalid_client",
            "error_description": "client_id must be a registered client",
        },
        headers=JSON,
    )


def test_a_json_invalid_client_registers_again_exactly_once(auth_client, vendor):
    other = _other_organization_member()
    _signed_up(auth_client)
    stale = _registered_long_ago()
    vendor.refusal = _invalid_client_json
    vendor.forget(stale.client_id)

    first = _start(auth_client)

    assert first.status_code == 200, first.json()
    fresh = _query(first.json()["result"]["authorize_url"])["client_id"]
    assert fresh != stale.client_id
    assert len(vendor.registrations) == 2
    assert _only_client().client_id == fresh

    # The vendor forgets the new one too, within the window: neither this
    # organization nor another registers again; the person is told plainly.
    vendor.forget(fresh)
    for client in (auth_client, other):
        again = _start(client)
        assert (again.status_code, again.json()["code"]) == (
            409,
            "oauth_client_refused",
        )
        assert "client_id" not in again.content.decode()
    assert len(vendor.registrations) == 2
    assert len(_registration_posts(vendor)) == 2
    assert _only_client().client_id == fresh


def test_a_redirect_back_with_invalid_client_registers_again(auth_client, vendor):
    """A vendor that redirects to our callback with ``error=invalid_client``
    (the look follows no redirect; it reads the Location) said so too."""
    _signed_up(auth_client)
    stale = _registered_long_ago()

    def redirect(query):
        location = (
            CALLBACK
            + "?"
            + urlencode({"error": "invalid_client", "state": query["state"]})
        )
        return _response(302, raw=b"", headers={"Location": location})

    vendor.refusal = redirect
    vendor.forget(stale.client_id)

    response = _start(auth_client)

    assert response.status_code == 200, response.json()
    fresh = _query(response.json()["result"]["authorize_url"])["client_id"]
    assert fresh != stale.client_id
    assert len(vendor.registrations) == 2


def test_a_redirect_elsewhere_naming_invalid_client_is_not_believed(
    auth_client, vendor
):
    _signed_up(auth_client)
    before = _registered_long_ago()
    vendor.authorize_answer = _response(
        302,
        raw=b"",
        headers={"Location": "https://elsewhere.example/cb?error=invalid_client"},
    )

    _unchanged(vendor, before, _start(auth_client))


def test_a_re_registration_that_did_not_go_through_is_not_tried_again_soon(
    auth_client, vendor
):
    """The guard is the issuer's, kept in the database: a re-registration the
    vendor did not answer still counts, so a second structured refusal within
    the window, from another organization's member, sends no registration and
    keeps the stored client."""
    other = _other_organization_member()
    _signed_up(auth_client)
    stale = _registered_long_ago()
    vendor.refusal = _invalid_client_json
    vendor.forget(stale.client_id)
    vendor.registration_status = 503

    first = _start(auth_client)

    assert first.status_code in (409, 502), first.json()
    assert len(_registration_posts(vendor)) == 2
    assert AgentccMCPConnectState.objects.count() == 0

    vendor.registration_status = None  # the vendor answers again
    second = _start(other)

    assert (second.status_code, second.json()["code"]) == (
        409,
        "oauth_client_refused",
    )
    assert len(_registration_posts(vendor)) == 2
    assert len(vendor.registrations) == 1
    assert _only_client().client_id == stale.client_id
