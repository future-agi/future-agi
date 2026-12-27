"""Two authorization servers: an answer counts at the address that its sign-in
named, and leads to our console only. Many vendors do not name themselves in their
answer (``iss``, RFC 9207), so each of those has an address of its own (RFC 9700,
section 4.4.2).
"""

import base64
import hashlib
import json
import logging
import threading
from urllib.parse import urlencode, urlsplit

import pytest
from django.test import Client

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    CALLBACK,
    CALLBACK_PATH,
    CONSOLE,
    ISSUER,
    _response,
)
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

pytestmark = pytest.mark.django_db

OTHER = "https://auth.other.example"
OTHER_VERIFIER = "the-verifier-of-the-other-server-0123456789-abcdefgh"


class TwoVendors(AppVendor):
    """The app's vendor, and beside it another server with an authorization
    server of its own."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.token_requests = []

    def fetch(self, url, *, method="GET", data=None, **kwargs):
        parts = urlsplit(url)
        if parts.hostname == "mcp.other.example":
            return _response(
                200,
                {
                    "resource": "https://mcp.other.example/mcp",
                    "authorization_servers": [OTHER],
                },
            )
        if parts.hostname != "auth.other.example":
            return super().fetch(url, method=method, data=data, **kwargs)
        if method == "GET":
            return _response(
                200,
                {
                    "issuer": OTHER,
                    "authorization_endpoint": f"{OTHER}/authorize",
                    "token_endpoint": f"{OTHER}/token",
                    "code_challenge_methods_supported": ["S256"],
                    "client_id_metadata_document_supported": True,
                },
            )
        self.token_requests.append(dict(data or {}))
        return _response(200, {"access_token": "other", "token_type": "Bearer"})


def _add_other(org):
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    config.mcp["servers"]["other"] = {
        "url": "https://mcp.other.example/mcp",
        "transport": "http",
        "credential": {"mode": "per_user"},
    }
    config.save(update_fields=["mcp"])


def _browser(started):
    browser = Client()
    for name, morsel in started.cookies.items():
        browser.cookies[name] = morsel.value
    return browser


def _own_address(redirect_uri):
    path = urlsplit(redirect_uri).path
    assert path.startswith(CALLBACK_PATH) and path != CALLBACK_PATH
    return path


@pytest.fixture(params=["registered", "document"])
def vendor(request, answers, settings):  # noqa: F811
    """A vendor that does not name itself in its answers, and knows us as a
    client it registered or by our document."""
    by_document = request.param == "document"
    if by_document:  # which a vendor can read at a public address only
        settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = (
            "https://api.example.com" + CALLBACK_PATH
        )
    return answers(TwoVendors(iss=False, cimd=by_document, dcr=not by_document))


def _set_up_vendor(client, vendor):
    saved = _set_up(client, host="auth.vendor.example")
    assert saved.status_code == 201, saved.json()


def test_an_answer_at_another_address_is_not_taken(auth_client, organization, vendor):
    _set_up_vendor(auth_client, vendor)
    _add_other(organization)
    ours = _query(_start(auth_client))
    started = _start(auth_client, "other")
    state = _query(started)["state"]

    challenge = hashlib.sha256(OTHER_VERIFIER.encode()).digest()
    code, _ = vendor.authorize(
        f"{ISSUER}/authorize?"
        + urlencode(
            {
                "client_id": ours["client_id"],
                "redirect_uri": ours["redirect_uri"],
                "code_challenge": base64.urlsafe_b64encode(challenge)
                .rstrip(b"=")
                .decode(),
                "code_challenge_method": "S256",
                "resource": APP_URL,
                "state": state,
            }
        )
    )
    page = _browser(started).get(
        urlsplit(ours["redirect_uri"]).path, {"code": code, "state": state}
    )

    assert vendor.token_requests == []
    assert page.status_code == 400
    assert not AgentccMCPCredential.objects.exists()


def test_the_vendor_sends_people_to_no_other_address_of_ours(auth_client, vendor):
    _set_up_vendor(auth_client, vendor)
    query = _query(_start(auth_client))

    _own_address(query["redirect_uri"])
    if vendor.registrations:
        known = vendor.registrations[-1]["redirect_uris"]
    else:
        document = Client().get(urlsplit(query["client_id"]).path).json()
        assert document["client_id"] == query["client_id"]
        known = document["redirect_uris"]
    assert known == [query["redirect_uri"]]


def test_a_sign_in_finishes_at_the_vendors_own_address_only(
    auth_client, organization, vendor
):
    _set_up_vendor(auth_client, vendor)
    for path, finishes in ((CALLBACK_PATH, False), (None, True)):
        started = _start(auth_client)
        url = started.json()["result"]["authorize_url"]
        code, state = vendor.authorize(url)
        path = path or _own_address(_query(started)["redirect_uri"])
        page = _browser(started).get(path, {"code": code, "state": state})
        assert page.status_code == (200 if finishes else 400), page.content
        assert AgentccMCPCredential.objects.exists() is finishes


def test_a_vendor_that_names_itself_keeps_the_one_address(
    auth_client,
    organization,
    answers,  # noqa: F811
):
    vendor = answers(TwoVendors(iss=True))
    _set_up_vendor(auth_client, vendor)
    _add_other(organization)
    assert vendor.registrations[-1]["redirect_uris"] == [CALLBACK]
    assert _query(_start(auth_client))["redirect_uri"] == CALLBACK

    # Its name does not fit the sign-in with the other one.
    started = _start(auth_client, "other")
    answer = {"code": "c", "state": _query(started)["state"], "iss": ISSUER}
    page = _browser(started).get(CALLBACK_PATH, answer)
    assert page.status_code == 400
    assert vendor.token_requests == []


@pytest.mark.parametrize("tag", ["0" * 16, "nothex", "../callback"])
def test_a_made_up_address_finishes_nothing(auth_client, vendor, tag):
    _set_up_vendor(auth_client, vendor)
    started = _start(auth_client)
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])

    page = _browser(started).get(
        f"{CALLBACK_PATH}{tag}/", {"code": code, "state": state}
    )

    assert page.status_code in (400, 401, 403, 404)
    assert not AgentccMCPCredential.objects.exists()


def test_the_page_after_the_sign_in_names_the_host_it_was_for(
    auth_client, organization, vendor
):
    _set_up_vendor(auth_client, vendor)
    _add_other(organization)
    started = _start(auth_client, "other")
    query = _query(started)
    path = urlsplit(query["redirect_uri"]).path
    page = _browser(started).get(path, {"code": "c", "state": query["state"]})
    assert b"Sign-in for this app at mcp.other.example" in page.content

    # Also when nothing was connected.
    started = _start(auth_client, "other")
    answer = {"error": "access_denied", "state": _query(started)["state"]}
    page = _browser(started).get(path, answer)
    assert page.status_code == 400
    assert b"Sign-in for this app at mcp.other.example" in page.content


def test_the_page_after_the_sign_in_leads_to_our_console_only(
    auth_client, vendor, settings
):
    settings.FRONTEND_BASE_URL = CONSOLE.removesuffix("/dashboard/gateway/integrations")
    _set_up_vendor(auth_client, vendor)
    started = _start(auth_client)
    code, state = vendor.authorize(started.json()["result"]["authorize_url"])
    elsewhere = "https://other.example/"

    page = _browser(started).get(
        _own_address(_query(started)["redirect_uri"]),
        {
            "code": code,
            "state": state,
            **dict.fromkeys(
                ("next", "return_url", "return_to", "redirect_uri", "app"), elsewhere
            ),
        },
        headers={"referer": elsewhere, "origin": elsewhere},
    )

    assert page.status_code == 200
    assert "Location" not in page
    assert b"other.example" not in page.content
    assert CONSOLE.encode() in page.content


@pytest.mark.parametrize("which", ["own", "shared", "end-user"])
def test_the_code_stays_out_of_the_access_log(auth_client, vendor, which):
    _set_up_vendor(auth_client, vendor)
    path = {
        "own": _own_address(_query(_start(auth_client))["redirect_uri"]),
        "shared": CALLBACK_PATH,
        "end-user": connect.HOSTED_CALLBACK_PATH,
    }[which]
    query = "code=not-for-the-log&state=nor-this"

    def logged(name, *args):
        record = logging.LogRecord(name, 20, "", 0, "%s", args, None)
        assert all(f.filter(record) for f in logging.getLogger(name).filters)
        return json.dumps(record.args, default=str)

    asked = {"path": path, "query_string": query}
    for shown in (
        logged("granian.access", asked),
        logged("granian.access", {**asked, "path": f"/api{path}?{query}"}),
        logged("django.server", f"GET {path}?{query} HTTP/1.1", "200", "1"),
        logged("django.server", f"GET {path[:-1]}?{query} HTTP/1.1", "200", "1"),
    ):
        assert path[:-1] in shown
        assert "not-for-the-log" not in shown and "nor-this" not in shown


def test_two_admins_who_save_at_once_share_one_client(answers):  # noqa: F811
    """The second registration comes while the first is on its way."""
    vendor = answers(AppVendor(iss=False))
    found = connect.discover(APP_URL)
    register, first = vendor.fetch, threading.Event()

    def fetch(url, *, method="GET", **kwargs):
        if url == vendor.registration_endpoint and not first.is_set():
            first.set()
            connect.register_shared_client(found)
        return register(url, method=method, **kwargs)

    connect.mcp_safe_fetch.fetch = fetch
    try:
        used = connect._registered_client(found)
    finally:
        connect.mcp_safe_fetch.fetch = register

    assert len(vendor.registrations) == 2
    stored = AgentccMCPUpstreamClient.objects.get()
    # The one that was stored first, also for the admin who came second.
    assert used.client_id == stored.client_id == "dcr-client-1"
