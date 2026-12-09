"""Hosted connect links for an app's own end users (slice 1).

An organization's backend, holding an org API key, mints a short-lived link
for one of ITS OWN end users, named by its own opaque ``external_user_id``.
The end user opens the hosted start page with no Future AGI sign-in. Each test
is one property of the mint endpoint or the start page's binding check
(agentcc/docs/HOSTED-CONNECT-END-USERS.md). Nothing here reaches a network.
"""

import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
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
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

MINT = "/agentcc/connect-links/"
HOSTED = "/agentcc/hosted-connect/{}/start/"
API_ORIGIN = "https://api.example.test"
REDIRECT = "https://app.customer.example/connected"
RETURN_ORIGIN = "https://app.customer.example"
RETURN_URL = RETURN_ORIGIN + "/connect/return"
REFUSAL = {"code": "link_invalid"}
PREVIEW_ENV = "AGENTCC_HOSTED_CONNECT_PREVIEW"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch, organization):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    # Slice 1 is a preview, off by default; these tests exercise it switched on.
    monkeypatch.setenv(PREVIEW_ENV, "true")
    _register_return_origin(organization)


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


def _register_return_origin(org, origins=(RETURN_ORIGIN,)):
    """The origins the org registered for the proof's return redirect."""
    AgentccHostedConnectSettings.objects.update_or_create(
        organization=org, defaults={"return_origins": list(origins)}
    )


def _key_client(org, user, kind="user"):
    key = OrgApiKey.objects.create(organization=org, user=user, type=kind)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture
def backend(organization, user, config):
    """The organization's own backend: an Owner's org API key."""
    return _key_client(organization, user)


def _owner_org():
    org = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:6]}")
    owner = User.objects.create_user(
        email=f"eu-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=workspace,
        role="workspace_admin",
        level=Level.OWNER,
        is_active=True,
        organization_membership=membership,
    )
    seed_config(org)
    _register_return_origin(org)
    return org, _key_client(org, owner)


def _mint(client, **body):
    body.setdefault("external_user_id", "customer-user-42")
    body.setdefault("server_id", SERVER_ID)
    body.setdefault("return_url", RETURN_URL)
    return client.post(MINT, body, format="json")


def _minted(client, **body):
    response = _mint(client, **body)
    assert response.status_code == 201, response.content
    return response.json()["result"]


def _link_of(url):
    return parse_qs(urlsplit(url).query)["link"][0]


def _check(org_id, link, browser=None):
    """The start page's GET: checks the link, writes nothing."""
    return (browser or Client()).get(HOSTED.format(org_id), {"link": link})


def _open(org_id, link, browser=None):
    """The start page's POST (its Continue button): consumes the link."""
    return (browser or Client()).post(HOSTED.format(org_id), {"link": link})


def _assert_refused_everywhere(org_id, link):
    _assert_refused(_check(org_id, link))
    _assert_refused(_open(org_id, link))


def _assert_refused(response):
    assert response.status_code == 403
    body = response.json()
    assert body.get("code") == REFUSAL["code"]
    # One answer for every failure: the same message, no detail.
    assert body == _canonical_refusal()
    assert not [
        n for n in response.cookies if n.startswith(hosted_connect.COOKIE_PREFIX)
    ]


def _canonical_refusal():
    response = _open(str(uuid.uuid4()), "not-a-link")
    assert response.status_code == 403
    return response.json()


# --- Mint ------------------------------------------------------------------------


def test_mint_with_an_org_api_key_returns_a_url_and_its_expiry(organization, backend):
    before = timezone.now()
    result = _minted(backend)
    url = result["url"]
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}" == API_ORIGIN
    assert parts.path == HOSTED.format(organization.pk)
    assert _link_of(url)
    expires_at = timezone.datetime.fromisoformat(
        result["expires_at"].replace("Z", "+00:00")
    )
    assert (
        before + timedelta(minutes=9)
        <= expires_at
        <= timezone.now() + timedelta(minutes=10, seconds=1)
    )
    end_user = AgentccEndUser.objects.get(
        organization=organization, external_user_id="customer-user-42"
    )
    link = AgentccEndUserConnectLink.objects.get(organization=organization)
    assert link.end_user_id == end_user.pk
    assert link.server_id == SERVER_ID
    assert link.used_at is None
    # The sealed link is never stored, only its row.
    assert _link_of(url) not in str(
        AgentccEndUserConnectLink.objects.values().get(pk=link.pk)
    )


def test_a_second_link_reuses_the_end_user_principal(organization, backend):
    _minted(backend)
    _minted(backend)
    assert AgentccEndUser.objects.filter(organization=organization).count() == 1
    assert (
        AgentccEndUserConnectLink.objects.filter(organization=organization).count() == 2
    )


def test_mint_with_a_browser_session_is_refused(organization, auth_client, config):
    response = _mint(auth_client)
    assert response.status_code == 403
    assert not AgentccEndUser.objects.exists()
    assert not AgentccEndUserConnectLink.objects.exists()


def test_mint_without_credentials_is_refused(config):
    response = _mint(APIClient())
    assert response.status_code in (401, 403)
    assert not AgentccEndUserConnectLink.objects.exists()


def test_mint_with_a_members_key_is_refused(organization, workspace, config):
    person, _ = member(organization, workspace)
    response = _mint(_key_client(organization, person))
    assert response.status_code == 403
    assert not AgentccEndUserConnectLink.objects.exists()


@pytest.mark.parametrize(
    "external_user_id",
    ["", "a" * 129, "has space", "café", "a/b", "#shared", "x\n", 42, None],
)
def test_an_invalid_external_user_id_is_refused(backend, external_user_id):
    response = _mint(backend, external_user_id=external_user_id)
    assert response.status_code == 400
    assert not AgentccEndUser.objects.exists()


@pytest.mark.parametrize(
    "external_user_id", ["a", "a" * 128, "user.42:tenant-7@example.com", "A_b-C"]
)
def test_a_valid_external_user_id_is_kept_as_given(
    organization, backend, external_user_id
):
    _minted(backend, external_user_id=external_user_id)
    assert AgentccEndUser.objects.get(organization=organization).external_user_id == (
        external_user_id
    )


@pytest.mark.parametrize("server_id", ["nope", "shared-one", "BAD!id", ""])
def test_an_unknown_or_not_addable_server_is_refused(backend, server_id):
    response = _mint(backend, server_id=server_id)
    assert response.status_code == 400
    assert not AgentccEndUserConnectLink.objects.exists()


def test_a_redirect_is_refused_when_the_org_allows_none(backend):
    response = _mint(backend, success_redirect_uri=REDIRECT)
    assert response.status_code == 400
    assert not AgentccEndUserConnectLink.objects.exists()


@pytest.mark.parametrize(
    "redirect",
    [
        "https://evil.example/connected",
        "https://app.customer.example/connected/other",
        "https://app.customer.example/connected#frag",
        "https://user@app.customer.example/connected",
        "http://app.customer.example/connected",
        "javascript:alert(1)",
    ],
)
def test_a_redirect_not_on_the_allow_list_is_refused(organization, backend, redirect):
    AgentccHostedConnectSettings.objects.update_or_create(
        organization=organization, defaults={"success_redirect_uris": [REDIRECT]}
    )
    response = _mint(backend, success_redirect_uri=redirect)
    assert response.status_code == 400
    assert not AgentccEndUserConnectLink.objects.exists()


def test_a_redirect_on_the_allow_list_is_kept(organization, backend):
    AgentccHostedConnectSettings.objects.update_or_create(
        organization=organization, defaults={"success_redirect_uris": [REDIRECT]}
    )
    _minted(backend, success_redirect_uri=REDIRECT)
    link = AgentccEndUserConnectLink.objects.get(organization=organization)
    assert link.success_redirect_uri == REDIRECT


def test_mint_is_rate_limited_per_organization(organization, backend, monkeypatch):
    monkeypatch.setattr(hosted_connect, "MINT_LIMIT_PER_MINUTE", 3)
    for _ in range(3):
        _minted(backend)
    response = _mint(backend)
    assert response.status_code == 429
    assert int(response["Retry-After"]) > 0
    assert (
        AgentccEndUserConnectLink.objects.filter(organization=organization).count() == 3
    )
    # Another organization's budget is its own.
    _, other = _owner_org()
    _minted(other)


# --- Hosted start page ------------------------------------------------------------


def test_the_start_page_shows_a_valid_link_without_using_it_up(organization, backend):
    result = _minted(backend)
    link = _link_of(result["url"])
    # A link scanner, unfurler or prefetch only GETs: twice, here.
    for _ in range(2):
        response = Client().get(result["url"].removeprefix(API_ORIGIN))
        assert response.status_code == 200
        assert response["Cache-Control"] == "no-store"
        assert not response.cookies
        assert b'method="post"' in response.content
        assert link.encode() in response.content
    assert AgentccEndUserConnectLink.objects.get().used_at is None


def test_the_start_page_opens_a_valid_link_without_any_sign_in(organization, backend):
    link = _link_of(_minted(backend)["url"])
    response = _open(organization.pk, link)
    assert response.status_code in (200, 302, 303)
    assert response["Cache-Control"] == "no-store"
    assert response["Referrer-Policy"] == "no-referrer"
    (name,) = [
        n for n in response.cookies if n.startswith(hosted_connect.COOKIE_PREFIX)
    ]
    cookie = response.cookies[name]
    assert cookie["secure"] and cookie["httponly"]
    link = AgentccEndUserConnectLink.objects.get(organization=organization)
    assert link.used_at is not None
    assert link.browser_hash and link.browser_hash != cookie.value


def test_an_expired_link_is_refused(organization, backend, monkeypatch):
    link = _link_of(_minted(backend)["url"])
    later = timezone.now() + timedelta(minutes=11)
    monkeypatch.setattr(timezone, "now", lambda: later)
    _assert_refused_everywhere(organization.pk, link)


def test_an_expired_row_is_refused_even_if_the_seal_has_not(organization, backend):
    link = _link_of(_minted(backend)["url"])
    AgentccEndUserConnectLink.objects.update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    _assert_refused_everywhere(organization.pk, link)


def test_a_reused_link_is_refused(organization, backend):
    link = _link_of(_minted(backend)["url"])
    assert _open(organization.pk, link).status_code in (200, 302, 303)
    _assert_refused_everywhere(organization.pk, link)


def _end_user_payload():
    row = AgentccEndUserConnectLink.objects.select_related("end_user").get()
    return {
        "v": 1,
        "org_id": str(row.organization_id),
        "link_id": str(row.pk),
        "server_id": row.server_id,
        "external_user_id": row.end_user.external_user_id,
    }


def test_a_link_sealed_under_the_connect_purpose_is_refused(
    organization, user, backend
):
    _minted(backend)
    # A gateway connect binding, as the gateway seals it.
    binding = connect.seal_binding(str(organization.pk), SERVER_ID, str(user.pk))
    _assert_refused_everywhere(organization.pk, binding)
    # A payload that is a valid end-user link in every way but its purpose:
    # only the purpose (HKDF info and AAD) refuses it.
    forged = connect.seal_state("connect", _end_user_payload(), timedelta(minutes=5))
    _assert_refused_everywhere(organization.pk, forged)
    assert AgentccEndUserConnectLink.objects.get().used_at is None
    # The same payload under the end-user purpose opens: the control.
    resealed = connect.seal_state(
        hosted_connect.PURPOSE, _end_user_payload(), timedelta(minutes=5)
    )
    assert _open(organization.pk, resealed).status_code in (200, 302, 303)


def test_an_end_user_link_never_opens_under_the_connect_purpose(backend):
    link = _link_of(_minted(backend)["url"])
    assert connect.open_state("connect", link) is None
    assert connect.open_binding(link) is None
    assert connect.open_state(hosted_connect.PURPOSE, link) == _end_user_payload()


@pytest.mark.parametrize("where", [0, 20, -2])
def test_a_tampered_link_is_refused(organization, backend, where):
    link = _link_of(_minted(backend)["url"])
    i = where % len(link)
    flipped = "A" if link[i] != "A" else "B"
    tampered = link[:i] + flipped + link[i + 1 :]
    assert tampered != link
    _assert_refused_everywhere(organization.pk, tampered)
    assert AgentccEndUserConnectLink.objects.get().used_at is None


@pytest.mark.parametrize("link", ["", "x" * 5000])
def test_an_empty_or_oversized_link_is_refused(organization, backend, link):
    _assert_refused_everywhere(organization.pk, link)


def test_another_orgs_link_cannot_be_opened_under_this_org(organization, backend):
    other_org, other = _owner_org()
    link = _link_of(_minted(other)["url"])
    _assert_refused_everywhere(organization.pk, link)
    # The refused attempt consumed nothing: the link still opens under its own org.
    assert AgentccEndUserConnectLink.objects.get(organization=other_org).used_at is None
    assert _open(other_org.pk, link).status_code in (200, 302, 303)


def test_a_link_whose_row_is_gone_is_refused(organization, backend):
    link = _link_of(_minted(backend)["url"])
    AgentccEndUserConnectLink.objects.all().delete()
    _assert_refused_everywhere(organization.pk, link)


def test_a_link_for_a_server_no_longer_per_user_is_refused(
    organization, backend, config
):
    link = _link_of(_minted(backend)["url"])
    config.mcp["servers"][SERVER_ID]["credential"] = {"mode": "shared"}
    config.save(update_fields=["mcp"])
    _assert_refused_everywhere(organization.pk, link)


def test_the_start_page_ignores_a_signed_in_session(organization, backend, user):
    # Neither needed nor used: a real signed-in Django session changes nothing.
    link = _link_of(_minted(backend)["url"])
    browser = Client()
    browser.force_login(user)
    assert _check(organization.pk, link, browser).status_code == 200
    response = _open(organization.pk, link, browser)
    assert response.status_code in (200, 302, 303)
    assert [n for n in response.cookies if n.startswith(hosted_connect.COOKIE_PREFIX)]


def test_the_start_page_refuses_other_methods(organization, backend):
    link = _link_of(_minted(backend)["url"])
    response = Client().put(HOSTED.format(organization.pk), {"link": link})
    assert response.status_code == 405
    assert AgentccEndUserConnectLink.objects.get().used_at is None


@pytest.mark.parametrize("value", ["", "false", "0", "no", "on"])
def test_hosted_connect_is_off_when_the_flag_is_set_to_anything_but_true(
    organization, backend, monkeypatch, value
):
    link = _link_of(_minted(backend)["url"])
    monkeypatch.setenv(PREVIEW_ENV, value)
    assert _mint(backend).status_code == 404
    assert APIClient().post(MINT, {}, format="json").status_code == 404
    for response in (_check(organization.pk, link), _open(organization.pk, link)):
        assert response.status_code == 404
        assert not response.cookies
    assert AgentccEndUserConnectLink.objects.count() == 1
    assert AgentccEndUserConnectLink.objects.get().used_at is None


def test_the_start_page_names_the_organization_and_warns_about_forwarded_links(
    organization, backend
):
    organization.display_name = "Acme <Corp>"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])
    response = _check(organization.pk, link)
    assert response.status_code == 200
    content = response.content
    assert b"Acme &lt;Corp&gt;" in content and b"Acme <Corp>" not in content
    assert b"If someone sent you this link" in content
    assert b"Check before you continue" in content
    assert b"Only continue if you started this from" in content
    # Opening sends the browser on to the developer's page with the proof; the
    # warning is on the page it comes back to, the continue page.
    assert _open(organization.pk, link).status_code == 303


def test_the_start_page_falls_back_to_the_organization_name(organization, backend):
    organization.display_name = ""
    organization.save(update_fields=["display_name"])
    response = _check(organization.pk, _link_of(_minted(backend)["url"]))
    assert response.status_code == 200
    assert __import__("html").escape(organization.name).encode() in response.content


def test_the_start_form_posts_to_the_path_without_the_link_in_the_query(
    organization, backend
):
    response = _check(organization.pk, _link_of(_minted(backend)["url"]))
    assert response.status_code == 200
    action = HOSTED.format(organization.pk)
    assert f'<form method="post" action="{action}">'.encode() in response.content


def test_a_racing_open_that_passed_the_check_still_cannot_consume_a_used_link(
    organization, backend, monkeypatch
):
    """Two posts can both pass check_link before either consumes the row; only
    the conditional UPDATE on used_at IS NULL stops the second."""
    link = _link_of(_minted(backend)["url"])
    stale = hosted_connect.check_link(organization.pk, link)  # the racer's read
    first = hosted_connect.open_link(organization.pk, link)
    monkeypatch.setattr(hosted_connect, "check_link", lambda org_id, sealed: stale)
    with pytest.raises(hosted_connect.LinkInvalid):
        hosted_connect.open_link(organization.pk, link)
    row = AgentccEndUserConnectLink.objects.get()
    assert row.browser_hash == first.link.browser_hash
