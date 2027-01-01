"""Per-user upstream OAuth connect (M25x): a member connects their own account
on a vendor MCP server, and nobody else can complete it for them.

Each test is one property. The vendor is ``FakeVendor``, answered in place of
the SSRF-guarded fetcher (the fetcher's own properties are in
test_mcp_safe_fetch.py), and the gateway's cache purge is recorded, so no test
reaches a network.
"""

import base64
import uuid
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.utils import timezone
from structlog.testing import capture_logs

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.services import gateway_client, mcp_safe_fetch
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import mcp_upstream_tokens as upstream_tokens
from agentcc.services.credential_manager import decrypt_token
from agentcc.services.mcp_shared_oauth import _is_intuit_issuer
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    CLIENT_METADATA,
    CONSOLE,
    INTERNAL_SECRET,
    ISSUER,
    SERVER_ID,
    SERVER_URL,
    START,
    FakeVendor,
    member,
    move_server,
    seed_config,
)

pytestmark = pytest.mark.django_db

Status = AgentccMCPCredential.Status


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


@pytest.fixture
def vendor():
    fake = FakeVendor()
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        yield fake


@pytest.fixture
def purges():
    calls = []

    def purge(org_id, server_id, user_id=None, *, disconnected=False):
        calls.append((org_id, server_id, user_id))
        return True

    with patch.object(connect.gateway_credentials, "purge", purge):
        yield calls


@pytest.fixture
def config(organization, user):
    return seed_config(organization)


def _start(client, server_id=SERVER_ID, **body):
    return client.post(START.format(server_id), body, format="json")


def _started(client, **body):
    response = _start(client, **body)
    assert response.status_code == 200, response.json()
    url = response.json()["result"]["authorize_url"]
    (name,) = [n for n in response.cookies if n.startswith(connect.COOKIE_PREFIX)]
    return url, name, response.cookies[name]


def _callback(browser, **params):
    return browser.get(CALLBACK_PATH, params)


def _connect(client, vendor, browser=None, *, iss=ISSUER):
    """A whole connect: the start, the vendor's sign-in, the callback in the
    browser that started it."""
    url, name, cookie = _started(client)
    browser = browser or Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)
    params = {"code": code, "state": state}
    if iss is not None:
        params["iss"] = iss
    return _callback(browser, **params)


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def test_quickbooks_realm_id_callback_metadata_is_stored(
    auth_client, vendor, config, user, purges, monkeypatch
):
    # Make discovery and the callback use a real Intuit authorization-server host.
    import agentcc.tests.mcp_upstream_oauth_helpers as helpers

    monkeypatch.setattr(helpers, "ISSUER", "https://appcenter.intuit.com")
    vendor.issuer = helpers.ISSUER
    url, name, cookie = _started(auth_client)
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)
    response = _callback(
        browser,
        code=code,
        state=state,
        iss="https://appcenter.intuit.com",
        realmId="123456789",
    )
    assert response.status_code == 200, response.content
    credential = _user_rows(config.organization, user).first()
    assert credential is not None
    assert credential.oauth_metadata == {"realmId": "123456789"}
    served = upstream_tokens._served(credential, "ok", credential.token_expires_at)
    assert served.metadata == {"realmId": "123456789"}

    # A lookalike issuer is rejected before callback metadata can be captured.
    url, name, cookie = _started(auth_client)
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)
    evil = _callback(
        browser,
        code=code,
        state=state,
        iss="https://intuit.com.evil.example",
        realmId="987654321",
    )
    assert evil.status_code == 400, evil.content
    credential.refresh_from_db()
    assert credential.oauth_metadata == {"realmId": "123456789"}


def _user_rows(org, user):
    return AgentccMCPCredential.objects.filter(
        organization=org, server_id=SERVER_ID, scope="user", user=user
    )


# --- Property: the start needs the member's own login --------------------------


def test_start_requires_login_and_bound_user(
    api_client, auth_client, organization, user, workspace, config, vendor
):
    assert _start(api_client).status_code in (401, 403)

    other, _ = member(organization, workspace)
    bound_to_other = connect.seal_binding(
        str(organization.pk), SERVER_ID, str(other.pk)
    )
    refused = _start(auth_client, binding=bound_to_other)

    assert refused.status_code == 403
    assert refused.json()["code"] == "binding_mismatch"
    assert AgentccMCPConnectState.objects.count() == 0
    assert vendor.requests == []

    own = connect.seal_binding(str(organization.pk), SERVER_ID, str(user.pk))
    assert _start(auth_client, binding=own).status_code == 200


def test_start_other_user_403_nothing_started(
    auth_client, organization, user, workspace, config, vendor
):
    other, other_client = member(organization, workspace)
    for binding in (
        connect.seal_binding(str(organization.pk), SERVER_ID, str(user.pk)),
        connect.seal_binding(str(organization.pk), "shared-one", str(other.pk)),
        connect.seal_binding(str(uuid.uuid4()), SERVER_ID, str(other.pk)),
        "not-a-binding",
    ):
        response = _start(other_client, binding=binding)
        assert response.status_code == 403, binding
        assert response.json()["code"] in ("binding_mismatch", "binding_invalid")

    assert AgentccMCPConnectState.objects.count() == 0
    assert vendor.requests == []
    assert not any(n.startswith(connect.COOKIE_PREFIX) for n in response.cookies)


def test_a_binding_opens_only_with_the_internal_secret_and_before_it_expires(
    organization, user, monkeypatch
):
    sealed = connect.seal_binding(str(organization.pk), SERVER_ID, str(user.pk))
    assert connect.open_binding(sealed) == {
        "org_id": str(organization.pk),
        "server_id": SERVER_ID,
        "user_id": str(user.pk),
    }
    expired = connect.seal_binding(
        str(organization.pk), SERVER_ID, str(user.pk), ttl=-timedelta(seconds=1)
    )
    assert connect.open_binding(expired) is None
    raw = bytearray(base64.urlsafe_b64decode(sealed + "=" * (-len(sealed) % 4)))
    raw[-1] ^= 1
    altered = base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()
    assert connect.open_binding(altered) is None

    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, "x" * 40 + "-another-secret")
    assert connect.open_binding(sealed) is None
    # The admin token never keys a binding, even when set as the secret.
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, ADMIN_TOKEN)
    assert connect.open_binding(sealed) is None


def test_a_connect_link_starts_nothing_and_sends_the_browser_to_the_console(
    organization, user, config, vendor
):
    binding = connect.seal_binding(str(organization.pk), SERVER_ID, str(user.pk))

    response = Client().get(START.format(SERVER_ID), {"binding": binding})

    assert response.status_code == 302
    target = urlsplit(response["Location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == CONSOLE
    assert _query(response["Location"]) == {"connect": SERVER_ID, "binding": binding}
    assert not response.cookies
    assert AgentccMCPConnectState.objects.count() == 0
    assert vendor.requests == []


def test_start_refuses_a_server_that_does_not_connect_each_member(
    auth_client, config, vendor
):
    shared = _start(auth_client, server_id="shared-one")
    missing = _start(auth_client, server_id="no-such-server")

    assert (shared.status_code, shared.json()["code"]) == (400, "server_not_per_user")
    assert (missing.status_code, missing.json()["code"]) == (404, "server_not_found")
    assert vendor.requests == []


# --- Property: PKCE S256, the resource, and our client --------------------------


def test_start_uses_cimd_pkce_resource(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)
    query = _query(url)

    assert url.startswith(ISSUER + "/authorize?")
    assert query["client_id"] == CLIENT_METADATA
    assert query["redirect_uri"] == CALLBACK
    assert query["code_challenge_method"] == "S256"
    assert len(query["code_challenge"]) == 43
    assert query["resource"] == SERVER_URL
    assert query["scope"] == "mcp"
    assert query["state"]
    row = AgentccMCPConnectState.objects.get()
    assert row.client_kind == "cimd"
    assert row.encrypted_verifier.startswith("enc::")
    assert query["state"] not in row.state_hash
    # The vendor redeems the code only with the verifier for that challenge.
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)
    assert _callback(browser, code=code, state=state, iss=ISSUER).status_code == 200
    assert _user_rows(organization, user).filter(status=Status.ACTIVE).count() == 1


def test_start_registers_a_client_when_the_server_takes_no_metadata_document(
    auth_client, organization, user, config, purges
):
    vendor = FakeVendor(cimd=False, dcr=True)
    # The admin's confirmed setup names the registration host.
    AgentccMCPRegistrationHost.objects.create(
        organization=organization, server_id="issues", host="auth.vendor.example"
    )
    with patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch):
        first, _, _ = _started(auth_client)
        second, _, _ = _started(auth_client)

    assert _query(first)["client_id"] == _query(second)["client_id"] == "dcr-client-1"
    assert len(vendor.registrations) == 1
    registration = vendor.registrations[0]
    assert registration["redirect_uris"] == [CALLBACK]
    assert registration["token_endpoint_auth_method"] == "none"
    # What the vendor's consent page shows of us.
    assert registration["client_name"] == "Future AGI"
    assert "logo_uri" not in registration
    assert "client_id" not in registration
    assert AgentccMCPUpstreamClient.objects.get().client_id == "dcr-client-1"


@pytest.mark.parametrize(
    ("vendor_kwargs", "status", "code"),
    [
        ({"cimd": False, "dcr": False}, 409, "oauth_client_unavailable"),
        ({"s256": False}, 502, "discovery_failed"),
        ({"issuer": "https://elsewhere.example"}, 502, "discovery_failed"),
        ({"resource": "https://other.example/mcp"}, 502, "discovery_failed"),
    ],
    ids=["no-client-method", "no-s256", "issuer-mismatch", "foreign-resource"],
)
def test_start_refuses_an_authorization_server_it_cannot_trust(
    auth_client, config, vendor_kwargs, status, code
):
    vendor = FakeVendor(**vendor_kwargs)
    with patch.object(connect.mcp_safe_fetch, "fetch", vendor.fetch):
        response = _start(auth_client)

    assert (response.status_code, response.json()["code"]) == (status, code)
    assert AgentccMCPConnectState.objects.count() == 0


def test_discovery_never_reaches_a_private_address(auth_client, config, monkeypatch):
    monkeypatch.delenv(mcp_safe_fetch.PRIVATE_ALLOW_ENV, raising=False)

    def private(host, *args, **kwargs):
        return [(None, None, None, "", ("10.0.0.5", 0))]

    def never(*args, **kwargs):
        raise AssertionError("a connection was opened")

    with (
        patch.object(mcp_safe_fetch.socket, "getaddrinfo", private),
        patch.object(mcp_safe_fetch, "_open_pool", never),
    ):
        response = _start(auth_client)

    assert (response.status_code, response.json()["code"]) == (502, "discovery_refused")
    assert AgentccMCPConnectState.objects.count() == 0


# --- Property: state is single use and bound to the starting browser -----------


def test_state_bound_to_host_cookie_single_use(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)

    assert name.startswith("__Host-")
    assert cookie["secure"] and cookie["httponly"]
    assert cookie["samesite"] == "Lax"
    assert cookie["path"] == "/"
    assert not cookie["domain"]
    assert int(cookie["max-age"]) == 600

    code, state = vendor.authorize(url)
    # Another browser, without the cookie: refused, and the state is spent.
    refused = _callback(Client(), code=code, state=state, iss=ISSUER)
    assert refused.status_code == 400
    assert b"<h1>Sign-in not checked</h1>" in refused.content
    assert b"We couldn&#x27;t check whether your sign-in was saved." in refused.content
    browser = Client()
    browser.cookies[name] = cookie.value
    replay = _callback(browser, code=code, state=state, iss=ISSUER)
    assert replay.status_code == 400
    assert b"<h1>Sign-in not checked</h1>" in replay.content
    assert b"We couldn&#x27;t check whether your sign-in was saved." in replay.content
    assert not _user_rows(organization, user).exists()
    assert purges == []


def test_a_second_callback_with_the_same_state_is_refused(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)

    assert _callback(browser, code=code, state=state, iss=ISSUER).status_code == 200
    browser.cookies[name] = cookie.value
    assert _callback(browser, code=code, state=state, iss=ISSUER).status_code == 400
    assert _user_rows(organization, user).count() == 1


def test_a_connect_left_over_ten_minutes_is_refused(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)
    AgentccMCPConnectState.objects.update(expires_at=timezone.now())
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)

    response = _callback(browser, code=code, state=state, iss=ISSUER)

    assert response.status_code == 400
    assert not _user_rows(organization, user).exists()


# --- Property: the issuer and the member are the ones the start bound -----------


@pytest.mark.parametrize(
    "iss", [None, "https://elsewhere.example"], ids=["missing", "other"]
)
def test_callback_checks_iss_and_state_user_binding(
    auth_client, organization, user, workspace, config, vendor, purges, iss
):
    response = _connect(auth_client, vendor, iss=iss)

    assert response.status_code == 400
    assert b"<h1>Sign-in did not finish</h1>" in response.content
    assert b"The sign-in didn&#x27;t finish. Start a new sign-in." in response.content
    assert not AgentccMCPCredential.objects.exists()


def test_the_token_is_stored_for_the_member_who_started(
    auth_client, organization, user, workspace, config, vendor, purges
):
    other, other_client = member(organization, workspace)

    # The callback carries no login: whoever's browser it is, the token is
    # the starting member's, and only that browser completes it.
    assert _connect(other_client, vendor).status_code == 200

    assert not _user_rows(organization, user).exists()
    assert _user_rows(organization, other).filter(status=Status.ACTIVE).count() == 1
    assert purges == [(str(organization.pk), SERVER_ID, str(other.pk))]


def test_a_member_removed_during_the_connect_gets_nothing(
    auth_client, organization, user, workspace, config, vendor, purges
):
    other, other_client = member(organization, workspace)
    url, name, cookie = _started(other_client)
    other.organization_memberships.update(is_active=False)
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)

    response = _callback(browser, code=code, state=state, iss=ISSUER)

    assert response.status_code == 400
    assert not _user_rows(organization, other).exists()


def test_a_server_moved_during_the_connect_gets_no_token(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)
    move_server(organization, "https://mcp.elsewhere.example/mcp")
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)

    response = _callback(browser, code=code, state=state, iss=ISSUER)

    assert response.status_code == 400
    assert not _user_rows(organization, user).exists()


# --- Property: tokens are encrypted, and the refresh token never leaves --------


def test_tokens_encrypted_refresh_never_returned(
    auth_client, organization, user, config, vendor, purges
):
    with capture_logs() as logs:
        page = _connect(auth_client, vendor)

    assert page.status_code == 200
    assert page["Cache-Control"] == "no-store"
    assert page["Referrer-Policy"] == "no-referrer"
    tokens = vendor.issued[0]
    row = _user_rows(organization, user).get()
    assert (row.kind, row.status, row.version) == ("oauth", "active", 1)
    assert row.encrypted_secret.startswith("enc::")
    assert row.encrypted_refresh.startswith("enc::")
    assert decrypt_token(row.encrypted_secret) == tokens["access_token"]
    assert decrypt_token(row.encrypted_refresh) == tokens["refresh_token"]
    assert row.oauth_issuer == ISSUER
    assert row.oauth_client_id == CLIENT_METADATA
    assert row.origin == "https://mcp.vendor.example:443"
    assert row.token_expires_at > timezone.now()
    listing = auth_client.get("/agentcc/mcp/credentials/").content.decode()
    for secret in (tokens["access_token"], tokens["refresh_token"]):
        assert secret not in page.content.decode()
        assert secret not in listing
        assert secret not in repr(logs)
        assert secret not in repr(row)


def test_reconnecting_replaces_the_token_in_place(
    auth_client, organization, user, config, vendor, purges
):
    _connect(auth_client, vendor)
    _connect(auth_client, vendor)

    row = _user_rows(organization, user).get()
    assert row.version == 2
    assert decrypt_token(row.encrypted_secret) == vendor.issued[1]["access_token"]


# --- Disconnect ---------------------------------------------------------------


def test_disconnect_revokes_and_purges(
    auth_client, organization, user, config, vendor, purges
):
    _connect(auth_client, vendor)
    purges.clear()

    response = auth_client.delete(f"/agentcc/mcp/connect/{SERVER_ID}/")

    assert response.status_code == 200
    assert response.json()["result"] == {
        "server_id": SERVER_ID,
        "disconnected": True,
        "gateway_synced": True,
        "cleanup_pending": False,
        "upstream_revocation": "confirmed",
    }
    assert vendor.revoked == [
        {
            "token": vendor.issued[0]["refresh_token"],
            "token_type_hint": "refresh_token",
            "client_id": CLIENT_METADATA,
        }
    ]
    row = _user_rows(organization, user).get()
    assert row.status == Status.REVOKED
    assert row.encrypted_refresh is None
    assert purges == [(str(organization.pk), SERVER_ID, str(user.pk))]
    assert auth_client.delete(f"/agentcc/mcp/connect/{SERVER_ID}/").status_code == 404


def test_disconnect_touches_only_the_members_own_connection(
    auth_client, organization, user, workspace, config, vendor, purges
):
    other, other_client = member(organization, workspace)
    _connect(auth_client, vendor)

    assert other_client.delete(f"/agentcc/mcp/connect/{SERVER_ID}/").status_code == 404
    assert _user_rows(organization, user).get().status == Status.ACTIVE
    assert vendor.revoked == []


# --- Our client metadata document --------------------------------------------


def test_client_metadata_document_names_its_own_url_and_one_redirect(settings):
    settings.FRONTEND_BASE_URL = "https://app.example.test/some/path?q=1"
    response = Client().get("/agentcc/mcp/connect/client.json")

    assert response.status_code == 200
    assert response.json() == {
        "client_id": CLIENT_METADATA,
        "client_name": "Future AGI",
        # The deployment's public console address, so a vendor's consent page
        # can say who is asking; no logo is sent.
        "client_uri": "https://app.example.test",
        "redirect_uris": [CALLBACK],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


# --- Property: the callback distinguishes unchecked storage from a blocker -----


def test_the_callback_says_connected_only_when_the_gateway_can_use_the_account(
    auth_client, organization, user, config, vendor, purges, monkeypatch
):
    url, name, cookie = _started(auth_client)
    browser = Client()
    browser.cookies[name] = cookie.value
    code, state = vendor.authorize(url)
    # The gateway takes a person's token from the API through the internal
    # channel. Without its secret the account is stored but nothing can use it.
    monkeypatch.delenv(connect.INTERNAL_SECRET_ENV)

    response = _callback(browser, code=code, state=state, iss=ISSUER)

    body = response.content.decode()
    assert response.status_code == 502
    assert "<h1>Connection not confirmed</h1>" in body
    assert (
        "Your account for this app has a saved sign-in, but the gateway can&#x27;t use it. "
        "Ask an admin to check the gateway connection."
    ) in body
    assert "<h1>Account saved</h1>" not in body
    assert "is connected" not in body
    assert "Connected" not in body


def test_the_callback_names_the_app_when_the_account_is_connected(
    auth_client, organization, user, config, vendor, purges
):
    response = _connect(auth_client, vendor)

    body = response.content.decode()
    assert response.status_code == 200
    assert "<h1>Account saved</h1>" in body
    assert "We haven&#x27;t checked whether agents can use this account." in body
    assert "Sign-in for this app" in body
    assert "is connected." not in body
    assert "Connected" not in body
    # No catalog mapping: do not use the raw server ID to open a drawer.
    assert 'href="/dashboard/gateway/integrations"' in body
    assert f"?app={SERVER_ID}" not in body


def test_a_declined_sign_in_says_so_and_nothing_was_connected(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)
    browser = Client()
    browser.cookies[name] = cookie.value
    _, state = vendor.authorize(url)

    response = _callback(browser, error="access_denied", state=state, iss=ISSUER)

    body = response.content.decode()
    assert response.status_code == 400
    assert "<h1>Sign-in did not finish</h1>" in body
    assert (
        "You declined access to this app. This sign-in did not connect a new account."
        in body
    )
    assert "nothing was connected." not in body
    assert "cancelled at the server" not in body
    assert 'href="/dashboard/gateway/integrations"' in body
    assert f"?app={SERVER_ID}" not in body
    assert not _user_rows(organization, user).exists()


def test_person_mode_vendor_server_error_returns_denied(
    auth_client, organization, user, config, vendor, purges
):
    url, name, cookie = _started(auth_client)
    browser = Client()
    browser.cookies[name] = cookie.value
    _, state = vendor.authorize(url)

    response = _callback(browser, error="server_error", state=state, iss=ISSUER)

    body = response.content.decode()
    assert response.status_code == 400
    assert "<h1>Sign-in did not finish</h1>" in body
    assert "This sign-in did not finish. It did not connect a new account." in body
    assert 'href="/dashboard/gateway/integrations"' in body
    assert not _user_rows(organization, user).exists()


def test_shared_mode_vendor_server_error_returns_denied(
    organization, workspace, vendor, purges
):
    from tfc.constants.levels import Level

    seed_config(
        organization,
        {
            SERVER_ID: {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "shared", "kind": "oauth"},
            }
        },
    )
    _, admin_client = member(organization, workspace, level=Level.ADMIN)
    url, name, cookie = _started(admin_client, mode="shared")
    browser = Client()
    browser.cookies[name] = cookie.value
    _, state = vendor.authorize(url)

    response = _callback(browser, error="server_error", state=state, iss=ISSUER)

    body = response.content.decode()
    assert response.status_code == 400
    assert "<h1>Sign-in did not finish</h1>" in body
    assert "This sign-in did not finish. It did not connect a new account." in body
    assert 'href="/dashboard/gateway/integrations"' in body
    assert not AgentccMCPCredential.objects.filter(
        organization=organization, server_id=SERVER_ID, scope="shared"
    ).exists()


@pytest.mark.parametrize(
    ("issuer", "expected"),
    [
        ("", False),
        ("not-a-url", False),
        ("http://", False),
        ("https://[invalid", False),
        ("https://intuit.com", True),
        ("https://INTUIT.COM", True),
        ("https://oauth.platform.intuit.com", True),
        ("https://appcenter.intuit.com/connect", True),
        ("https://evilintuit.com", False),
        ("https://intuit.com.evil.example", False),
    ],
)
def test_is_intuit_issuer_handles_missing_and_valid_hosts(issuer, expected):
    assert _is_intuit_issuer(issuer) is expected


def test_token_answer_metadata_defaults_to_none_and_serializes():
    expires = timezone.now() + timedelta(minutes=10)

    refusal = upstream_tokens.TokenAnswer("needs_reauth", SERVER_ID)
    assert refusal.metadata is None
    assert "metadata" not in refusal.body()

    default_ok = upstream_tokens.TokenAnswer(
        outcome="ok",
        server_id=SERVER_ID,
        access=connect.Sealed("tok-default"),
        expires_at=expires,
        version=1,
    )
    assert default_ok.metadata is None
    assert default_ok.body()["metadata"] == {}

    explicit_none = upstream_tokens.TokenAnswer(
        outcome="ok",
        server_id=SERVER_ID,
        access=connect.Sealed("tok-none"),
        expires_at=expires,
        version=2,
        metadata=None,
    )
    assert explicit_none.metadata is None
    assert explicit_none.body()["metadata"] == {}

    with_metadata = upstream_tokens.TokenAnswer(
        outcome="ok",
        server_id=SERVER_ID,
        access=connect.Sealed("tok-meta"),
        expires_at=expires,
        version=3,
        metadata={"realmId": "123456789"},
    )
    assert with_metadata.metadata == {"realmId": "123456789"}
    assert with_metadata.body()["metadata"] == {"realmId": "123456789"}
