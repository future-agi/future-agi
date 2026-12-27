"""A vendor drops the client that it registered for us: it prunes unused ones, or
resets a tenant. The next sign-in registers us again; without that, everybody
would end on the vendor's page that says "Client not found."
"""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as tokens
from agentcc.tests.mcp_upstream_oauth_helpers import _response
from agentcc.tests.test_connector_registers_by_itself import (  # noqa: F401
    APP,
    APP_URL,
    AppVendor,
    _query,
    _set_up,
    _settings,
    _start,
    answers,
)
from agentcc.tests.test_connector_sign_in_mix_up import _browser

pytestmark = pytest.mark.django_db


def _page(words, status=400):
    """A page for people, with what changes from one answer to the next."""

    def answer(query):
        body = f"""<html><head><script>var nonce="{query["state"]}"</script></head>
        <body><p>{words}</p><p>{query["client_id"]}</p></body></html>"""
        return _response(
            status, raw=body.encode(), headers={"Content-Type": "text/html"}
        )

    return answer


class Forgetful(AppVendor):
    """Knows the clients in ``known`` only, and says so on ``refusal``'s page.
    ``about_ours`` is its answer to a client it knows."""

    def __init__(self, refusal, about_ours=None, secret=False):
        super().__init__(iss=False)
        self.secret = secret
        self.refusal, self.about_ours = refusal, about_ours
        self.known = set()

    def _authorize_page(self, url):
        query = _parse(url)
        self.authorize_looks.append(query)
        if query["client_id"] not in self.known:
            return self.refusal(query)
        return (
            self.about_ours(query)
            if self.about_ours
            else _response(200, raw=b"<html>consent</html>")
        )

    def fetch(self, url, **kwargs):
        response = super().fetch(url, **kwargs)
        if url == self.registration_endpoint and response.status == 201:
            client_id = response.json()["client_id"]
            self.known.add(client_id)
            if self.secret:
                self.confidential[client_id] = f"secret-of-{client_id}"
                return _response(
                    201,
                    {
                        "client_id": client_id,
                        "client_secret": self.confidential[client_id],
                        "token_endpoint_auth_method": "client_secret_post",
                    },
                )
        return response


def _parse(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _age_client():
    """The window in which we do not register a second time is over."""
    row = AgentccMCPUpstreamClient.objects.get()
    past = row.registered_at - connect.CLIENT_RETRY_AFTER - timedelta(minutes=1)
    AgentccMCPUpstreamClient.objects.update(registered_at=past)


def _client_id(client):
    started = _start(client)
    assert started.status_code == 200, started.json()
    return _query(started)["client_id"]


@pytest.mark.parametrize(
    "refusal",
    [
        _page("Client not found."),
        _page("Unknown client", status=401),
        lambda query: _response(
            400,
            {"error": "invalid_client"},
            headers={"Content-Type": "application/json"},
        ),
    ],
    ids=["a page", "a page, 401", "the error code"],
)
def test_a_client_that_is_gone_is_registered_again(auth_client, answers, refusal):  # noqa: F811
    vendor = answers(Forgetful(refusal))
    assert _set_up(auth_client).status_code == 201
    assert _client_id(auth_client) == "dcr-client-1"
    assert len(vendor.authorize_looks) == 1

    _age_client()
    vendor.known.clear()

    assert _client_id(auth_client) == "dcr-client-2"
    assert AgentccMCPUpstreamClient.objects.get().client_id == "dcr-client-2"
    assert _client_id(auth_client) == "dcr-client-2"
    assert len(vendor.registrations) == 2


def test_a_page_about_something_else_does_not_end_the_client(auth_client, answers):  # noqa: F811
    vendor = answers(
        Forgetful(_page("Client not found."), about_ours=_page("Cookies are off."))
    )
    assert _set_up(auth_client).status_code == 201
    _age_client()

    assert _client_id(auth_client) == "dcr-client-1"
    assert len(vendor.registrations) == 1


def test_a_vendor_that_refuses_every_look_keeps_nobody_from_its_page(
    auth_client,
    answers,  # noqa: F811
):
    wall = _page("Please use a browser.")
    vendor = answers(Forgetful(wall, about_ours=wall))
    assert _set_up(auth_client).status_code == 201
    assert _client_id(auth_client) == "dcr-client-1"
    _age_client()

    # Once in the window, whoever asks, and the sign-in starts every time.
    assert [_client_id(auth_client) for _ in range(3)] == ["dcr-client-2"] * 3
    assert len(vendor.registrations) == 2


def test_without_a_new_client_the_sign_in_starts_with_the_old_one(
    auth_client,
    answers,  # noqa: F811
):
    vendor = answers(Forgetful(_page("Client not found.")))
    assert _set_up(auth_client).status_code == 201
    _age_client()
    vendor.known.clear()
    vendor.registration_status = 503
    assert _client_id(auth_client) == "dcr-client-1"


def test_only_where_the_admin_said_yes(auth_client, organization, answers):  # noqa: F811
    vendor = answers(Forgetful(_page("Client not found.")))
    assert _set_up(auth_client).status_code == 201
    found = connect.discover(APP_URL)
    client = connect._registered_client(found)
    _age_client()
    vendor.known.clear()
    AgentccMCPRegistrationHost.objects.update(host="elsewhere.example")

    kept = connect._client_the_vendor_knows(organization, APP, found, client)

    assert kept.client_id == "dcr-client-1"
    assert len(vendor.registrations) == 1


@pytest.mark.parametrize("secret", [False, True])
def test_a_wrong_guess_costs_no_account(
    auth_client,
    organization,
    user,
    answers,  # noqa: F811
    secret,
):
    wall = _page("Please use a browser.")
    vendor = answers(Forgetful(wall, about_ours=wall, secret=secret))
    vendor.expires_in = 60
    assert _set_up(auth_client).status_code == 201
    started = _start(auth_client)
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    path = urlsplit(_query(started)["redirect_uri"]).path
    page = _browser(started).get(path, {"code": code, "state": state})
    assert page.status_code == 200
    _age_client()

    # A client with a secret stays: its accounts need it.
    assert _client_id(auth_client) == ("dcr-client-1" if secret else "dcr-client-3")

    answer = tokens.upstream_token(str(organization.pk), str(user.pk), APP)
    assert answer.outcome == "refreshed"
