"""Hosted connect: the developer's confirm is bound to the browser that opened
the link (agentcc/docs/HOSTED-CONNECT-END-USERS.md, sections 2 and 3).

The mint takes a ``return_url`` allow-listed by origin. Opening the link sends
that browser to it with a one-time connect proof in the URL fragment, and the
confirm needs the proof, so a link forwarded to a victim cannot be confirmed
for the attacker's end user. Nothing here reaches a network.
"""

import hashlib
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from agentcc.models.hosted_connect import (
    AgentccEndUser,
    AgentccEndUserConnectLink,
    AgentccHostedConnectSettings,
)
from agentcc.services import gateway_client, hosted_connect
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CONSOLE,
    INTERNAL_SECRET,
    SERVER_ID,
    member,
    seed_config,
)
from agentcc.tests.test_hosted_connect_end_users import (
    HOSTED,
    MINT,
    PREVIEW_ENV,
    RETURN_ORIGIN,
    RETURN_URL,
    _key_client,
    _link_of,
    _mint,
    _minted,
    _open,
    _owner_org,
    _register_return_origin,
)

pytestmark = pytest.mark.django_db

CONFIRM = "/agentcc/connect-links/{}/confirm/"
CONTINUE = "/agentcc/hosted-connect/{}/{}/continue/"
SETTINGS = "/agentcc/hosted-connect-settings/"
EXTERNAL = "customer-user-42"
ATTACKER_USER = "attacker-user-x"
VICTIM_USER = "victim-user-7"
REFUSED = "return_url_not_allowed"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch, organization):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(PREVIEW_ENV, "true")
    _register_return_origin(organization)


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


@pytest.fixture
def backend(organization, user, config):
    return _key_client(organization, user)


def _fragment(response):
    assert response.status_code == 303, response.content
    return parse_qs(urlsplit(response["Location"]).fragment)


def _opened(backend, organization, external=EXTERNAL):
    """Mint and open in a fresh browser: (browser, link row, proof)."""
    minted = _minted(backend, external_user_id=external)
    browser = Client()
    response = _open(organization.pk, _link_of(minted["url"]), browser)
    link = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    return browser, link, _fragment(response)["connect_proof"][0]


def _confirm(client, link, proof, external=EXTERNAL):
    body = {"external_user_id": external}
    if proof is not None:
        body["connect_proof"] = proof
    return client.post(CONFIRM.format(link.pk), body, format="json")


def _unchanged(link):
    row = AgentccEndUserConnectLink.objects.get(pk=link.pk)
    return row.confirmed_at is None and row.proof_spent_at is None


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


# --- Mint: the return_url allow-list ----------------------------------------------


def test_mint_keeps_a_return_url_on_a_registered_origin(organization, backend):
    url = RETURN_ORIGIN + "/connect/return?step=2"
    result = _minted(backend, return_url=url)
    link = AgentccEndUserConnectLink.objects.get(pk=result["link_id"])
    assert link.return_url == url


@pytest.mark.parametrize(
    "return_url",
    [
        "https://evil.example/return",
        "http://app.customer.example/return",
        "https://app.customer.example:8443/return",
        "https://app.customer.example.evil.example/return",
        "https://evil.example/app.customer.example",
        "https://app.customer.example@evil.example/return",
        "https://user:pw@app.customer.example/return",
        "//app.customer.example/return",
        "//evil.example/return",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "https://app.customer.example\\@evil.example/",
        "https:\\\\evil.example/return",
        "https://app.customer.example/return#frag",
        "https://app.customer.example/return\n",
        " https://app.customer.example/return",
        "/return",
        "return",
    ],
)
def test_a_return_url_off_the_registered_origins_is_refused_at_mint(
    organization, backend, return_url
):
    response = _mint(backend, return_url=return_url)
    assert response.status_code == 400, response.content
    assert response.json().get("code") == REFUSED
    # Nothing exists to deliver a proof with.
    assert not AgentccEndUserConnectLink.objects.exists()
    assert not AgentccEndUser.objects.exists()


@pytest.mark.parametrize(
    "return_url",
    ["https://app.customer.example/\u0000", RETURN_ORIGIN + "/" + "a" * 2100],
)
def test_a_return_url_with_a_null_or_over_the_length_bound_is_refused(
    backend, return_url
):
    assert _mint(backend, return_url=return_url).status_code == 400
    assert not AgentccEndUserConnectLink.objects.exists()


@pytest.mark.parametrize("return_url", [None, "", 42, ["https://x.example/"]])
def test_mint_needs_a_return_url(backend, return_url):
    body = {"external_user_id": EXTERNAL, "server_id": SERVER_ID}
    if return_url is not None:
        body["return_url"] = return_url
    response = backend.post(MINT, body, format="json")
    assert response.status_code == 400
    assert not AgentccEndUserConnectLink.objects.exists()


def test_an_org_with_no_registered_origin_cannot_mint(organization, backend):
    _register_return_origin(organization, origins=())
    response = _mint(backend)
    assert response.status_code == 400
    assert response.json().get("code") == REFUSED
    assert not AgentccEndUserConnectLink.objects.exists()


def test_another_orgs_origin_does_not_allow_this_orgs_return_url(organization, backend):
    other_org, _ = _owner_org()
    _register_return_origin(other_org, origins=("https://other.example",))
    _register_return_origin(organization, origins=())
    response = _mint(backend, return_url="https://other.example/return")
    assert response.status_code == 400
    assert not AgentccEndUserConnectLink.objects.exists()


# --- The org's registered origins --------------------------------------------------


def test_an_admin_key_registers_and_reads_the_return_origins(organization, backend):
    response = backend.put(
        SETTINGS,
        {"return_origins": ["https://a.example", "https://b.example:8443"]},
        format="json",
    )
    assert response.status_code == 200, response.content
    stored = AgentccHostedConnectSettings.objects.get(organization=organization)
    assert stored.return_origins == ["https://a.example", "https://b.example:8443"]
    read = backend.get(SETTINGS)
    assert read.status_code == 200
    assert read.json()["result"]["return_origins"] == stored.return_origins
    assert read["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "origin",
    [
        "http://a.example",
        "https://a.example/path",
        "https://a.example/?q=1",
        "https://a.example#frag",
        "https://user@a.example",
        "https://*.a.example",
        "a.example",
        "javascript:alert(1)",
        "//a.example",
        "https://a.example\\",
        "",
        42,
    ],
)
def test_a_return_origin_that_is_not_a_bare_https_origin_is_refused(
    organization, backend, origin
):
    response = backend.put(SETTINGS, {"return_origins": [origin]}, format="json")
    assert response.status_code == 400
    assert AgentccHostedConnectSettings.objects.get(
        organization=organization
    ).return_origins == [RETURN_ORIGIN]


def test_a_members_key_cannot_register_return_origins(organization, workspace, backend):
    person, _ = member(organization, workspace)
    response = _key_client(organization, person).put(
        SETTINGS, {"return_origins": ["https://evil.example"]}, format="json"
    )
    assert response.status_code == 403
    assert AgentccHostedConnectSettings.objects.get(
        organization=organization
    ).return_origins == [RETURN_ORIGIN]


def test_a_browser_session_cannot_register_return_origins(
    organization, auth_client, backend
):
    response = auth_client.put(
        SETTINGS, {"return_origins": ["https://evil.example"]}, format="json"
    )
    assert response.status_code == 403
    assert APIClient().put(
        SETTINGS, {"return_origins": []}, format="json"
    ).status_code in (
        401,
        403,
    )
    assert AgentccHostedConnectSettings.objects.get(
        organization=organization
    ).return_origins == [RETURN_ORIGIN]


def test_registering_origins_touches_only_the_keys_org(organization, backend):
    other_org, _ = _owner_org()
    backend.put(SETTINGS, {"return_origins": ["https://mine.example"]}, format="json")
    assert AgentccHostedConnectSettings.objects.get(
        organization=other_org
    ).return_origins == [RETURN_ORIGIN]


def test_the_settings_route_does_not_exist_with_the_preview_off(
    organization, backend, monkeypatch
):
    monkeypatch.setenv(PREVIEW_ENV, "false")
    assert backend.get(SETTINGS).status_code == 404
    assert (
        backend.put(SETTINGS, {"return_origins": []}, format="json").status_code == 404
    )


# --- Opening issues the proof, once, in the fragment -------------------------------


def test_opening_sends_the_browser_to_the_return_url_with_the_proof_in_the_fragment(
    organization, backend
):
    minted = _minted(backend, return_url=RETURN_URL + "?step=2")
    response = _open(organization.pk, _link_of(minted["url"]))
    assert response.status_code == 303
    location = urlsplit(response["Location"])
    assert f"{location.scheme}://{location.netloc}" == RETURN_ORIGIN
    assert location.path == "/connect/return"
    # The proof is in the fragment, never in the query string.
    assert location.query == "step=2"
    fragment = parse_qs(location.fragment)
    assert fragment["link_id"] == [minted["link_id"]]
    (proof,) = fragment["connect_proof"]
    assert len(proof) >= 43  # at least 256 bits, URL-safe
    assert "connect_proof" not in response["Location"].split("#")[0]
    assert proof.encode() not in response.content
    assert all(proof not in morsel.value for morsel in response.cookies.values())
    assert response["Cache-Control"] == "no-store"
    assert response["Referrer-Policy"] == "no-referrer"
    assert [n for n in response.cookies if n.startswith("__Host-agentcc_")]


def test_only_the_proofs_hash_is_stored(organization, backend):
    _, link, proof = _opened(backend, organization)
    row = AgentccEndUserConnectLink.objects.get(pk=link.pk)
    assert row.proof_hash == _sha(proof)
    assert proof not in str(AgentccEndUserConnectLink.objects.values().get(pk=link.pk))
    window = row.proof_expires_at - timezone.now()
    assert timedelta(minutes=1) < window <= timedelta(minutes=5, seconds=1)
    assert row.proof_spent_at is None


def test_a_second_open_issues_no_second_proof(organization, backend):
    minted = _minted(backend)
    sealed = _link_of(minted["url"])
    first = _open(organization.pk, sealed)
    proof_hash = AgentccEndUserConnectLink.objects.get().proof_hash
    assert first.status_code == 303 and proof_hash
    second = _open(organization.pk, sealed)
    assert second.status_code == 403
    assert "Location" not in second
    assert AgentccEndUserConnectLink.objects.get().proof_hash == proof_hash


def test_a_link_does_not_open_once_its_return_origin_is_unregistered(
    organization, backend
):
    minted = _minted(backend)
    _register_return_origin(organization, origins=("https://other.example",))
    response = _open(organization.pk, _link_of(minted["url"]))
    assert response.status_code == 403
    assert "Location" not in response
    row = AgentccEndUserConnectLink.objects.get()
    assert row.used_at is None and not row.proof_hash


def test_viewing_the_start_page_issues_no_proof(organization, backend):
    minted = _minted(backend)
    response = Client().get(
        HOSTED.format(organization.pk), {"link": _link_of(minted["url"])}
    )
    assert response.status_code == 200
    row = AgentccEndUserConnectLink.objects.get()
    assert not row.proof_hash and row.proof_expires_at is None


# --- Confirm needs the proof --------------------------------------------------------


def test_a_confirm_with_the_proof_succeeds_and_spends_it(organization, backend):
    _, link, proof = _opened(backend, organization)
    assert _confirm(backend, link, proof).status_code == 200
    row = AgentccEndUserConnectLink.objects.get(pk=link.pk)
    assert row.confirmed_at is not None and row.proof_spent_at is not None


def test_a_confirm_without_a_proof_is_refused(organization, backend):
    _, link, _ = _opened(backend, organization)
    assert _confirm(backend, link, None).status_code in (400, 404)
    assert _confirm(backend, link, "").status_code in (400, 404)
    assert _unchanged(link)


def test_a_confirm_with_a_wrong_proof_is_refused(organization, backend):
    _, link, proof = _opened(backend, organization)
    for wrong in ("x" * len(proof), proof[:-1], proof + "A", proof.upper(), "0"):
        assert _confirm(backend, link, wrong).status_code == 404
    assert _unchanged(link)


def test_a_spent_proof_cannot_confirm_again(organization, backend):
    _, link, proof = _opened(backend, organization)
    assert _confirm(backend, link, proof).status_code == 200
    confirmed_at = AgentccEndUserConnectLink.objects.get(pk=link.pk).confirmed_at
    assert _confirm(backend, link, proof).status_code == 404
    row = AgentccEndUserConnectLink.objects.get(pk=link.pk)
    assert row.confirmed_at == confirmed_at


def test_a_proof_from_another_link_is_refused(organization, backend):
    _, first, first_proof = _opened(backend, organization)
    _, second, second_proof = _opened(backend, organization, external="someone-else")
    assert (
        _confirm(backend, second, first_proof, external="someone-else").status_code
        == 404
    )
    assert _confirm(backend, first, second_proof).status_code == 404
    assert _unchanged(first) and _unchanged(second)
    # Each link's own proof still works: nothing was spent by the refusals.
    assert _confirm(backend, first, first_proof).status_code == 200


def test_an_expired_proof_is_refused(organization, backend):
    _, link, proof = _opened(backend, organization)
    AgentccEndUserConnectLink.objects.filter(pk=link.pk).update(
        proof_expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert _confirm(backend, link, proof).status_code == 404
    assert _unchanged(link)


def test_the_proof_of_a_link_that_was_never_opened_does_not_exist(
    organization, backend
):
    minted = _minted(backend)
    link = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    assert _confirm(backend, link, "A" * 43).status_code == 404
    assert _unchanged(link)


def test_the_proof_alone_does_not_confirm_for_another_org(organization, backend):
    _, link, proof = _opened(backend, organization)
    _, other = _owner_org()
    assert _confirm(other, link, proof).status_code == 404
    assert _unchanged(link)


def test_the_proof_alone_does_not_confirm_for_another_end_user(organization, backend):
    _, link, proof = _opened(backend, organization)
    assert _confirm(backend, link, proof, external="someone-else").status_code == 404
    assert _unchanged(link)


def test_a_proof_that_expires_between_the_check_and_the_spend_is_not_spent(
    organization, backend, monkeypatch
):
    _, link, proof = _opened(backend, organization)
    real = hosted_connect.hmac.compare_digest

    def expire_then_compare(a, b):
        AgentccEndUserConnectLink.objects.filter(pk=link.pk).update(
            proof_expires_at=timezone.now() - timedelta(seconds=1)
        )
        return real(a, b)

    monkeypatch.setattr(hosted_connect.hmac, "compare_digest", expire_then_compare)
    assert _confirm(backend, link, proof).status_code == 404
    assert _unchanged(link)


@pytest.mark.parametrize(
    "return_url",
    [
        "https://\u0430pp.customer.example/return",
        "https://\xe9.customer.example/return",
        "https://app.customer.example./return",
        "https://app.customer%2eexample/return",
        "https://app.customer.example:%34%34%33/return",
        "https://app.customer.example:0/return",
        "https://app.customer.example:00443/return",
        "https://app.customer.example:99999/return",
        "https://xn--/return",
        "HTTPS://app.customer.example/return\t",
    ],
)
def test_a_lookalike_host_or_port_is_not_the_registered_origin(
    organization, backend, return_url
):
    response = _mint(backend, return_url=return_url)
    assert response.status_code == 400, return_url
    assert not AgentccEndUserConnectLink.objects.exists()


def test_the_origin_is_normalized_for_case_and_the_default_port(organization, backend):
    assert (
        hosted_connect.origin_of("https://App.Customer.Example:443/x") == RETURN_ORIGIN
    )
    assert hosted_connect.origin_of("https://app.customer.example:8443/x") == (
        "https://app.customer.example:8443"
    )
    for url in (
        "https://app.customer.example:0/x",
        "https://app.customer.example./x",
        "https://\u0430pp.customer.example/x",
    ):
        assert hosted_connect.origin_of(url) is None
    # A mixed-case URL of the registered origin mints; its origin compares equal.
    _minted(backend, return_url="https://APP.customer.example:443/connect/return")


@pytest.mark.parametrize(
    "origin", ["https://\u0430pp.example", "https://a.example.", "https://a.example:0"]
)
def test_such_origins_cannot_be_registered(organization, backend, origin):
    response = backend.put(SETTINGS, {"return_origins": [origin]}, format="json")
    assert response.status_code == 400


# --- The attack ----------------------------------------------------------------------


def test_a_forwarded_link_cannot_be_confirmed_for_the_attackers_user(
    organization, backend
):
    """The attacker mints for its own end user X and sends the URL to a victim.
    The victim's browser opens it, so the proof goes to the victim's browser
    and the developer's app, signed in as the victim. The attacker never has
    the proof and the victim's backend only confirms the victim's own id."""
    minted = _minted(backend, external_user_id=ATTACKER_USER)
    link = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    sealed = _link_of(minted["url"])
    victim_browser = Client()
    opened = _open(organization.pk, sealed, victim_browser)
    victim_proof = _fragment(opened)["connect_proof"][0]
    # What the attacker has: the URL they minted, the link id, X's id, and the
    # sealed link. None of it is the proof.
    for guess in ("", minted["link_id"], sealed, ATTACKER_USER, _sha(sealed)):
        assert _confirm(backend, link, guess, external=ATTACKER_USER).status_code in (
            400,
            404,
        )
    assert _unchanged(link)
    # The victim's backend confirms for the victim, who is not X: refused, and
    # the proof stays unspent.
    assert (
        _confirm(backend, link, victim_proof, external=VICTIM_USER).status_code == 404
    )
    assert _unchanged(link)
    # The victim's browser cannot start the upstream sign-in for X either: the
    # link is unconfirmed, so Continue only waits.
    waiting = victim_browser.post(CONTINUE.format(organization.pk, link.pk))
    assert waiting.status_code == 303
    assert waiting["Location"] == CONTINUE.format(organization.pk, link.pk)


def test_the_proof_is_not_reachable_from_the_attackers_requests(organization, backend):
    """The proof exists only in the opener's redirect fragment; nothing the
    attacker can fetch carries it."""
    _, link, proof = _opened(backend, organization)
    listing = backend.post(
        MINT,
        {
            "external_user_id": ATTACKER_USER,
            "server_id": SERVER_ID,
            "return_url": RETURN_URL,
        },
        format="json",
    )
    assert proof not in listing.content.decode()
    assert proof not in str(AgentccEndUserConnectLink.objects.values().get(pk=link.pk))


# --- Continue ----------------------------------------------------------------------


def test_the_continue_page_shows_its_button_to_the_opening_browser(
    organization, backend
):
    browser, link, _ = _opened(backend, organization)
    response = browser.get(CONTINUE.format(organization.pk, link.pk))
    assert response.status_code == 200
    # Unconfirmed: the page that waits and looks again by itself.
    assert b'http-equiv="refresh"' in response.content
    assert b">Check again</a>" in response.content
    assert response["Cache-Control"] == "no-store"
    # Reading it starts and writes nothing.
    assert _unchanged(link)
    assert not AgentccEndUserConnectLink.objects.get(pk=link.pk).completed_at


def test_the_continue_page_is_refused_to_another_browser(organization, backend):
    _, link, _ = _opened(backend, organization)
    response = Client().get(CONTINUE.format(organization.pk, link.pk))
    assert response.status_code == 403
    assert response.json().get("code") == "link_invalid"


# --- The preview default ---------------------------------------------------------------


def test_the_preview_is_on_when_the_flag_is_unset(organization, backend, monkeypatch):
    monkeypatch.delenv(PREVIEW_ENV, raising=False)
    assert _mint(backend).status_code == 201


@pytest.mark.parametrize("value", ["", "false", "0", "no", "on"])
def test_the_preview_is_off_when_the_flag_is_set_to_anything_but_true(
    organization, backend, monkeypatch, value
):
    monkeypatch.setenv(PREVIEW_ENV, value)
    assert _mint(backend).status_code == 404
    assert not AgentccEndUserConnectLink.objects.exists()
