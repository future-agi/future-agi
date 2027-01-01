"""Each social sign-in callback completes only a sign-in the same browser
started.

The real login view, sign-in store, callbacks and ID token verifiers run. The
providers are played by a fake at the views' HTTP client, which records every
call, so a refused callback can be shown never to exchange its code. The
signing key is synthetic and seeded into the verifiers' key cache, and every
host is under .invalid, so nothing leaves the process.
"""

import base64
import hashlib
import json
import time
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts import gcp_marketplace_utils as marketplace
from accounts.authentication import decrypt_message
from accounts.models.auth_token import AuthToken
from accounts.models.gcp_marketplace import GCPMarketplaceAccount
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.utils import (
    WORK_EMAIL_REQUIRED_MESSAGE,
    EmailDomainBlocked,
    WorkEmailRequired,
)
from saml2_auth import google_oauth, oauth_state, views
from saml2_auth.models import MicrosoftIdentityLink
from saml2_auth.oauth_state import (
    OAUTH_BROWSER_COOKIE,
    OAUTH_BROWSER_COOKIE_SECURE,
    OAUTH_LOGIN_TTL_SECONDS,
    OAuthStateRefused,
    browser_cookie_name,
    consume_oauth_login,
)
from saml2_auth.tests.oauth_helpers import CODE_PAGE, LOGIN_PATH, start_oauth_login

GOOGLE_CLIENT = "synthetic-google-client"
MICROSOFT_CLIENT = "synthetic-microsoft-client"
GOOGLE_HOST = "google.provider.invalid"
GITHUB_HOST = "github.provider.invalid"
GITHUB_API = "https://api.github.provider.invalid"
MICROSOFT_HOST = "microsoft.provider.invalid"
MICROSOFT_GRAPH = "https://graph.provider.invalid"
GOOGLE_KEYS_URL = "https://keys.google.provider.invalid/certs"
MICROSOFT_KEYS_URL = "https://keys.microsoft.provider.invalid/keys"
KID = "synthetic-state-key"
CODE = "synthetic-state-test-code"
ACCESS_TOKEN = "synthetic-state-test-access-token"
EMAIL = "oauth-state-owner@example.test"
MARKETPLACE_EMAIL = "oauth-state-marketplace@example.test"
DIRECTORY = "3f2a8c1e-5b7d-4e9a-8c6f-1a2b3c4d5e6f"
OBJECT_ID = "b5c1e7a2-9d3f-4a6b-8e2c-0f1a2b3c4d5e"
GENERIC = b"Unable to process OAuth callback"
CANCELLED = b"Sign-in was cancelled. Please try again."
START_AGAIN = (
    b"This sign-in is no longer available. "
    b"Restart from your original sign-in or Marketplace setup page."
)
INCOMPLETE = (
    b"Google sign-in was not completed. "
    b"Restart from your original sign-in or Marketplace setup page."
)
# The API's public URL (BASE_URL) on an http and an https deployment.
HTTP_BASE_URL = "http://api.example.test"
HTTPS_BASE_URL = "https://api.example.test"
CALLBACKS = {
    "google": "auth0_callback",
    "github": "github-callback",
    "microsoft": "microsoft-callback",
}
PROVIDERS = list(CALLBACKS)


def _base64_number(number):
    value = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture(scope="module")
def signing_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    public = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": KID,
        "n": _base64_number(numbers.n),
        "e": _base64_number(numbers.e),
    }
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return private, public


class _Reply:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _Providers:
    """Google, GitHub and Microsoft as the views' HTTP client sees them."""

    RequestException = requests.RequestException

    def __init__(self, private_key):
        self._private_key = private_key
        self.calls = []
        self.email = EMAIL
        self.google_name = "Synthetic Google"
        # The nonce signed into the next Microsoft ID token; None leaves it out.
        self.nonce = None

    def token_exchanges(self):
        return [url for method, url in self.calls if method == "POST"]

    def _sign(self, claims):
        return jwt.encode(
            claims, self._private_key, algorithm="RS256", headers={"kid": KID}
        )

    def _google_tokens(self):
        now = int(time.time())
        claims = {
            "iss": "https://accounts.google.com",
            "aud": GOOGLE_CLIENT,
            "sub": "synthetic-google-subject",
            "email": self.email,
            "email_verified": True,
            "name": self.google_name,
            "iat": now,
            "exp": now + 300,
        }
        return {"access_token": ACCESS_TOKEN, "id_token": self._sign(claims)}

    def _microsoft_tokens(self):
        now = int(time.time())
        claims = {
            "iss": f"https://login.microsoftonline.com/{DIRECTORY}/v2.0",
            "aud": MICROSOFT_CLIENT,
            "sub": "synthetic-pairwise-subject",
            "tid": DIRECTORY,
            "oid": OBJECT_ID,
            "email": self.email,
            "preferred_username": self.email,
            # Microsoft vouches for the email's domain, so no Graph read runs.
            "xms_edov": True,
            "name": "Synthetic Microsoft",
            "iat": now,
            "nbf": now,
            "exp": now + 300,
        }
        if self.nonce is not None:
            claims["nonce"] = self.nonce
        return {"access_token": ACCESS_TOKEN, "id_token": self._sign(claims)}

    def post(self, url, **_kwargs):
        self.calls.append(("POST", url))
        host = urlparse(url).hostname
        if host == GOOGLE_HOST:
            return _Reply(200, self._google_tokens())
        if host == GITHUB_HOST:
            return _Reply(200, {"access_token": ACCESS_TOKEN})
        if host == MICROSOFT_HOST:
            return _Reply(200, self._microsoft_tokens())
        return _Reply(404, {})

    def get(self, url, **_kwargs):
        self.calls.append(("GET", url))
        if url == f"{GITHUB_API}/user":
            import zlib

            return _Reply(
                200,
                {
                    "id": zlib.crc32(self.email.encode()) + 1,
                    "email": self.email,
                    "name": "Synthetic GitHub",
                    "login": "synthetic",
                },
            )
        if url == f"{GITHUB_API}/user/emails":
            return _Reply(
                200,
                [{"email": self.email, "primary": True, "verified": True}],
            )
        if url == f"{MICROSOFT_GRAPH}/me":
            return _Reply(
                200,
                {
                    "mail": self.email,
                    "userPrincipalName": self.email,
                    "displayName": "Synthetic Microsoft",
                },
            )
        return _Reply(404, {})


@pytest.fixture
def providers(signing_key, settings, monkeypatch):
    private, public = signing_key
    fake = _Providers(private)
    monkeypatch.setattr(views, "requests", fake)
    monkeypatch.setattr(google_oauth, "requests", fake)
    monkeypatch.setattr(views, "AUTH0_DOMAIN", GOOGLE_HOST)
    monkeypatch.setattr(views, "AUTH0_CLIENT_ID", GOOGLE_CLIENT)
    monkeypatch.setattr(
        views, "GOOGLE_USERINFO_API", "https://userinfo.google.provider.invalid"
    )
    monkeypatch.setattr(views, "GITHUB_OAUTH_URL", f"https://{GITHUB_HOST}")
    monkeypatch.setattr(views, "GITHUB_API_ENDPOINT", GITHUB_API)
    monkeypatch.setattr(views, "MICROSOFT_OAUTH_URL", f"https://{MICROSOFT_HOST}")
    monkeypatch.setattr(views, "MICROSOFT_CLIENT_ID", MICROSOFT_CLIENT)
    monkeypatch.setattr(views, "MICROSOFT_GRAPH_API", MICROSOFT_GRAPH)
    settings.GOOGLE_OAUTH_JWKS_URL = GOOGLE_KEYS_URL
    settings.MICROSOFT_OAUTH_JWKS_URL = MICROSOFT_KEYS_URL
    cache.clear()
    # The verifiers read keys from their cache first, so no key fetch runs.
    for prefix, url in (
        ("google-oauth-jwks:", GOOGLE_KEYS_URL),
        ("microsoft-oauth-jwks:", MICROSOFT_KEYS_URL),
    ):
        cache.set(prefix + hashlib.sha256(url.encode()).hexdigest(), [public], 3600)
    # Sign-in and sign-up send product events; keep them off the network.
    with (
        patch("saml2_auth.views.track_mixpanel_event"),
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
    ):
        yield fake
    cache.clear()


@pytest.fixture
def owner(db):
    org = Organization.objects.create(name="Synthetic OAuth state")
    return User.objects.create_user(
        email=EMAIL,
        name="Synthetic Owner",
        password="synthetic-password",
        organization=org,
    )


def _start(client, provider, providers, **params):
    """Start a sign-in in ``client``; Microsoft's next token gets its nonce."""
    query = start_oauth_login(client, provider, **params)
    if provider == "microsoft":
        providers.nonce = query["nonce"]
    return query


def _callback(client, provider, state):
    params = {"code": CODE}
    if state is not None:
        params["state"] = state
    return client.get(reverse(CALLBACKS[provider]), params)


def _signed_in(response):
    assert response.status_code == 302
    parsed = urlparse(response["Location"])
    assert "sso_code" not in parse_qs(parsed.query)
    query = parse_qs(parsed.fragment)
    assert "denied" not in query
    assert query["sso_code"]
    assert "sso_token" not in query
    return query


def _assert_refused(
    response: HttpResponse, reason: bytes = GENERIC, reason_code: str | None = None
) -> None:
    assert response.status_code == 302
    encoded = urlsafe_base64_encode(reason)
    expected = f"{views.default_error_next_url}&reason={encoded}"
    if reason_code:
        expected += f"&reason_code={reason_code}"
    assert response["Location"] == expected
    query = parse_qs(urlparse(response["Location"]).query)
    assert query["denied"] == ["true"]
    assert urlsafe_base64_decode(query["reason"][0]) == reason
    assert "sso_code" not in query
    assert "sso_token" not in query


def _failed_code(provider: str) -> str | None:
    """The reason_code on a failed callback; only Google's callback sets one."""
    return "oauth_callback_failed" if provider == "google" else None


def _counts():
    return (
        AuthToken.objects.count(),
        User.objects.count(),
        MicrosoftIdentityLink.objects.count(),
        Organization.objects.count(),
        OrganizationMembership.objects.count(),
    )


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_sign_in_started_in_the_same_browser_completes(providers, owner, provider):
    client = APIClient()
    query = _start(client, provider, providers)
    assert query["state"]
    # Only Microsoft's sign-in carries an OpenID Connect nonce.
    assert ("nonce" in query) == (provider == "microsoft")
    before = AuthToken.objects.filter(user=owner).count()
    _signed_in(_callback(client, provider, query["state"]))
    assert AuthToken.objects.filter(user=owner, is_active=True).count() == before + 1
    assert len(providers.token_exchanges()) == 1


def _handoff_binders(response):
    return [name for name in response.cookies if "fai_handoff_b_" in name]


def _signed_in_by_address(response, owner):
    """The redirect a page loaded before one-time codes reads: the session in
    the query, and nothing in the fragment, which that page ignores."""
    assert response.status_code == 302
    assert response["Location"].partition("?")[0] == views.default_next_url
    parsed = urlparse(response["Location"])
    assert parsed.fragment == ""
    query = parse_qs(parsed.query)
    assert set(query) == {"sso_token", "is_new_user"}
    assert query["is_new_user"] == ["false"]
    session = AuthToken.objects.get(user=owner, is_active=True)
    assert decrypt_message(query["sso_token"][0])["id"] == str(session.id)
    assert _handoff_binders(response) == []


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_page_from_before_codes_gets_the_redirect_it_reads(
    providers, owner, settings, provider
):
    settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED = True
    client = APIClient()
    state = _start(client, provider, providers, code_page=False)["state"]
    _signed_in_by_address(_callback(client, provider, state), owner)


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("legacy_enabled", [True, False])
def test_a_page_that_redeems_codes_never_gets_a_token_in_the_address(
    providers, owner, settings, provider, legacy_enabled
):
    settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED = legacy_enabled
    client = APIClient()
    response = _callback(client, provider, _start(client, provider, providers)["state"])
    _signed_in(response)
    assert "sso_token" not in response["Location"]
    assert len(_handoff_binders(response)) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_with_the_old_redirect_switched_off_every_page_gets_a_code(
    providers, owner, settings, provider
):
    settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED = False
    client = APIClient()
    state = _start(client, provider, providers, code_page=False)["state"]
    response = _callback(client, provider, state)
    _signed_in(response)
    assert "sso_token" not in response["Location"]


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("code_page", [True, False])
def test_the_callback_cannot_change_how_a_sign_in_ends(
    providers, owner, settings, provider, code_page
):
    settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED = True
    client = APIClient()
    state = _start(client, provider, providers, code_page=code_page)["state"]
    # The callback claims the opposite of what the start said.
    claim = {"HTTP_X_FI_TOKEN_TRANSPORT": "cookie"} if code_page else CODE_PAGE
    response = client.get(
        reverse(CALLBACKS[provider]), {"code": CODE, "state": state}, **claim
    )
    if code_page:
        _signed_in(response)
        assert "sso_token" not in response["Location"]
    else:
        _signed_in_by_address(response, owner)


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_start_without_the_marker_gives_another_browser_nothing(
    providers, owner, settings, provider
):
    settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED = True
    state = _start(APIClient(), provider, providers, code_page=False)["state"]
    counts = _counts()
    _assert_refused(
        _callback(APIClient(), provider, state), reason_code=_failed_code(provider)
    )
    assert providers.token_exchanges() == []
    assert _counts() == counts


@pytest.mark.django_db
def test_a_sign_in_the_previous_release_started_completes_for_its_page(
    providers, owner, settings
):
    settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED = True
    client = APIClient()
    state = _start(client, "google", providers, code_page=False)["state"]
    # That release stored no word about codes.
    key = "oauth_login_state:" + hashlib.sha256(state.encode()).hexdigest()
    stored = cache.get(key)
    del stored["redeems_code"]
    cache.set(key, stored, timeout=OAUTH_LOGIN_TTL_SECONDS)
    _signed_in_by_address(_callback(client, "google", state), owner)


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    ("env_type", "base_url", "name", "secure"),
    [
        ("local", "http://localhost:8000", OAUTH_BROWSER_COOKIE, ""),
        # An http self-host that runs with ENV_TYPE=production: the browser
        # would drop a Secure cookie, so the plain name is used.
        ("production", HTTP_BASE_URL, OAUTH_BROWSER_COOKIE, ""),
        ("production", HTTPS_BASE_URL, OAUTH_BROWSER_COOKIE_SECURE, True),
        # Secure follows the scheme, not ENV_TYPE.
        ("local", HTTPS_BASE_URL, OAUTH_BROWSER_COOKIE_SECURE, True),
    ],
)
def test_sign_in_start_sets_a_browser_cookie(
    providers, settings, provider, env_type, base_url, name, secure
):
    settings.ENV_TYPE = env_type
    settings.BASE_URL = base_url
    assert browser_cookie_name() == name
    response = APIClient().get(LOGIN_PATH, {"provider": provider})
    assert response.status_code == 200
    url = response.json()["result"]["url"]
    names = {OAUTH_BROWSER_COOKIE, OAUTH_BROWSER_COOKIE_SECURE}
    assert names & set(response.cookies) == {name}
    cookie = response.cookies[name]
    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"
    assert cookie["secure"] == secure
    # Path=/ so the cookie also reaches a callback published under a path
    # prefix, and no Domain, as the __Host- prefix requires.
    assert cookie["path"] == "/"
    assert cookie["domain"] == ""
    assert int(cookie["max-age"]) == OAUTH_LOGIN_TTL_SECONDS
    # The browser value stays in the cookie; only a random state travels.
    assert cookie.value not in url
    state = parse_qs(urlparse(url).query)["state"][0]
    assert state != cookie.value
    assert len(state) >= 32


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_production_over_http_completes_with_the_plain_cookie(
    providers, owner, settings, provider
):
    settings.ENV_TYPE = "production"
    settings.BASE_URL = HTTP_BASE_URL
    client = APIClient()
    query = _start(client, provider, providers)
    names = {OAUTH_BROWSER_COOKIE, OAUTH_BROWSER_COOKIE_SECURE}
    assert names & set(client.cookies) == {OAUTH_BROWSER_COOKIE}
    cookie = client.cookies[OAUTH_BROWSER_COOKIE]
    assert cookie["path"] == "/"
    assert cookie["secure"] == ""
    _signed_in(_callback(client, provider, query["state"]))
    assert len(providers.token_exchanges()) == 1


COOKIE_MODES = [
    # Non-Secure modes: only the plain name is read, so a __Host- cookie is
    # refused.
    ("local", "http://localhost:8000", OAUTH_BROWSER_COOKIE),
    ("production", HTTP_BASE_URL, OAUTH_BROWSER_COOKIE),
    # Secure mode: only the __Host- name is read, so the plain name another
    # subdomain could set is refused.
    ("production", HTTPS_BASE_URL, OAUTH_BROWSER_COOKIE_SECURE),
]


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(("env_type", "base_url", "name"), COOKIE_MODES)
def test_only_the_cookie_name_for_the_current_mode_is_read(
    providers, owner, settings, provider, env_type, base_url, name
):
    settings.ENV_TYPE = env_type
    settings.BASE_URL = base_url
    other_name = (
        OAUTH_BROWSER_COOKIE_SECURE
        if name == OAUTH_BROWSER_COOKIE
        else OAUTH_BROWSER_COOKIE
    )
    client = APIClient()
    state = _start(client, provider, providers)["state"]
    assert browser_cookie_name() == name
    value = client.cookies[name].value
    # The issued value under the other mode's name counts as another browser.
    request = RequestFactory().get(reverse(CALLBACKS[provider]))
    request.COOKIES = {other_name: value}
    with pytest.raises(OAuthStateRefused) as refused:
        consume_oauth_login(request, provider, state)
    assert str(refused.value) == "browser_mismatch"
    other = APIClient()
    other.cookies[other_name] = value
    _assert_refused(
        _callback(other, provider, state), reason_code=_failed_code(provider)
    )
    assert providers.token_exchanges() == []
    # Neither refusal used the state up for the browser that started it.
    _signed_in(_callback(client, provider, state))
    assert len(providers.token_exchanges()) == 1


CALLBACK_URL_SETTINGS = {
    "google": ("AUTH0_CALLBACK_URL", "/saml2_auth/auth/callback/"),
    "github": ("GITHUB_CALLBACK_URL", "/saml2_auth/github/callback/"),
    "microsoft": ("MICROSOFT_CALLBACK_URL", "/saml2_auth/microsoft/callback/"),
}


def _path_matches(cookie_path, request_path):
    """RFC 6265 section 5.1.4: whether a browser sends a cookie with
    ``cookie_path`` on a request for ``request_path``. Django's test client
    sends every cookie whatever its path, so this check stands in for the
    browser."""
    if request_path == cookie_path:
        return True
    if request_path.startswith(cookie_path):
        return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"
    return False


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_callback_under_an_api_path_prefix_still_gets_the_cookie(
    providers, owner, settings, monkeypatch, provider, scheme
):
    # The API is published under /api behind a proxy that strips the prefix
    # (deploy/README.md, single-origin topology), so BASE_URL ends in /api and
    # the provider sends the browser to /api/saml2_auth/.../callback/.
    prefixed_base_url = f"{scheme}://app.example.test/api"
    settings.ENV_TYPE = "production"
    settings.BASE_URL = prefixed_base_url
    setting, route = CALLBACK_URL_SETTINGS[provider]
    monkeypatch.setattr(views, setting, prefixed_base_url + route)
    client = APIClient()
    response = client.get(LOGIN_PATH, {"provider": provider}, **CODE_PAGE)
    assert response.status_code == 200
    query = parse_qs(urlparse(response.json()["result"]["url"]).query)
    callback_path = urlparse(query["redirect_uri"][0]).path
    assert callback_path == "/api" + route
    expected = (
        OAUTH_BROWSER_COOKIE_SECURE if scheme == "https" else OAUTH_BROWSER_COOKIE
    )
    assert browser_cookie_name() == expected
    cookie = response.cookies[expected]
    assert cookie["path"] == "/"
    # The browser sends this cookie to the prefixed callback. The path it had
    # before, /saml2_auth/, would not have been sent there.
    assert _path_matches(cookie["path"], callback_path)
    assert not _path_matches("/saml2_auth/", callback_path)
    if provider == "microsoft":
        providers.nonce = query["nonce"][0]
    # With the prefix stripped by the proxy, Django sees its own route.
    _signed_in(_callback(client, provider, query["state"][0]))
    assert len(providers.token_exchanges()) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(("env_type", "base_url", "name"), COOKIE_MODES)
def test_a_cookie_value_with_a_trailing_newline_is_not_reused(
    providers, settings, env_type, base_url, name
):
    settings.ENV_TYPE = env_type
    settings.BASE_URL = base_url
    assert browser_cookie_name() == name
    client = APIClient()
    start_oauth_login(client, "google")
    issued = client.cookies[name].value
    # The test client's cookie jar refuses control characters, so the value
    # with a trailing newline is given to the request directly.
    request = RequestFactory().get(LOGIN_PATH, {"provider": "google"})
    request.COOKIES = {name: issued + "\n"}
    replaced = oauth_state.begin_oauth_login(request, "google").browser_value
    assert replaced not in (issued, issued + "\n")
    assert len(replaced) == 43


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_each_sign_in_gets_a_new_state(providers, provider):
    client = APIClient()
    first = start_oauth_login(client, provider)
    second = start_oauth_login(client, provider)
    assert first["state"] != second["state"]
    if provider == "microsoft":
        assert first["nonce"] != second["nonce"]


def _denied(reason: str):
    return call.warning("oauth_callback_denied", provider="auth0", reason=reason)


def _authorize_failed(error_code: str):
    return call.error("oauth_authorize_failed", provider="auth0", error_code=error_code)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("params", "expected", "message", "reason_code"),
    [
        (
            {"error": "access_denied"},
            _denied("authorization_cancelled"),
            CANCELLED,
            "authorization_cancelled",
        ),
        (
            {"error": "access_denied", "code": CODE},
            _denied("authorization_cancelled"),
            CANCELLED,
            "authorization_cancelled",
        ),
        (
            {"error": "consent_required", "code": CODE},
            _denied("authorization_incomplete"),
            INCOMPLETE,
            "authorization_incomplete",
        ),
        (
            {"error": "server_error"},
            _authorize_failed("server_error"),
            GENERIC,
            "oauth_callback_failed",
        ),
        (
            {"error": "synthetic-provider-detail", "code": CODE},
            _authorize_failed("other"),
            GENERIC,
            "oauth_callback_failed",
        ),
        ({}, _denied("code_missing"), GENERIC, "code_missing"),
        ({"code": ""}, _denied("code_missing"), GENERIC, "code_missing"),
    ],
    ids=[
        "cancelled",
        "cancelled-with-code",
        "incomplete-with-code",
        "provider-error",
        "unknown-error-with-code",
        "no-code",
        "blank-code",
    ],
)
def test_google_authorization_return_stops_before_exchange(
    providers, params, expected, message, reason_code
):
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    counts = _counts()
    with patch.object(views, "logger") as log:
        response = client.get(
            reverse("auth0_callback"),
            {**params, "state": state, "error_description": EMAIL},
        )
    _assert_refused(response, message, reason_code)
    assert log.mock_calls == [expected]
    assert providers.calls == []
    assert _counts() == counts


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("reply", "event", "fields"),
    [
        (
            requests.Timeout(CODE),
            "oauth_callback_failed",
            {"reason": "token_exchange_failed", "error_class": "Timeout"},
        ),
        (
            _Reply(503, {"error_description": EMAIL}),
            "oauth_token_exchange_failed",
            {"status_code": 503},
        ),
        (
            _Reply(200, []),
            "oauth_callback_failed",
            {"reason": "token_exchange_failed", "error_class": "AttributeError"},
        ),
        (_Reply(200, {"access_token": ACCESS_TOKEN}), "oauth_id_token_missing", {}),
        (
            _Reply(200, {"id_token": CODE}),
            "oauth_identity_rejected",
            {"error_class": "DecodeError"},
        ),
    ],
    ids=["timeout", "status", "not-an-object", "no-id-token", "unreadable-id-token"],
)
def test_google_exchange_fault_returns_a_fixed_reason(providers, reply, event, fields):
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    counts = _counts()
    with (
        patch.object(providers, "post", side_effect=[reply]) as post,
        patch.object(views, "logger") as log,
    ):
        response = _callback(client, "google", state)
    post.assert_called_once()
    _assert_refused(response, reason_code="oauth_callback_failed")
    log.error.assert_called_once_with(event, provider="auth0", **fields)
    log.warning.assert_not_called()
    for marker in (CODE, state, ACCESS_TOKEN, EMAIL):
        assert marker not in repr(log.mock_calls)
    assert _counts() == counts


@pytest.mark.django_db
def test_google_state_store_fault_is_reported_before_exchange(providers):
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    with (
        patch.object(oauth_state, "cache") as store,
        patch.object(views, "logger") as log,
    ):
        store.get.side_effect = RuntimeError(state)
        response = _callback(client, "google", state)
    _assert_refused(response, reason_code="oauth_callback_failed")
    log.error.assert_called_once_with(
        "oauth_callback_failed",
        provider="auth0",
        reason="state_check_failed",
        error_class="RuntimeError",
    )
    assert state not in repr(log.mock_calls)
    assert providers.calls == []


@pytest.mark.django_db
def test_google_profile_fault_does_not_block_sign_in(providers, owner):
    # The identity is verified before the name lookup; a missing display name
    # is logged as a warning and the sign-in completes.
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    before = AuthToken.objects.filter(user=owner, is_active=True).count()
    providers.google_name = None
    with patch.object(views, "logger") as log:
        response = _callback(client, "google", state)
    _signed_in(response)
    # The fake profile endpoint answers 404.
    log.warning.assert_called_once_with(
        "oauth_profile_exchange_failed", provider="google", status_code=404
    )
    log.error.assert_not_called()
    assert [method for method, _url in providers.calls] == ["POST", "GET"]
    assert AuthToken.objects.filter(user=owner, is_active=True).count() == before + 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("model", "method", "reason"),
    [
        (User, "filter", "account_resolution_failed"),
        (AuthToken, "create", "session_issue_failed"),
    ],
)
def test_google_account_store_fault_does_not_complete_sign_in(
    providers, owner, model, method, reason
):
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    counts = _counts()
    with (
        patch.object(model.objects, method, side_effect=RuntimeError(EMAIL)) as store,
        patch.object(views, "logger") as log,
    ):
        response = _callback(client, "google", state)
    store.assert_called_once()
    _assert_refused(response, reason_code="oauth_callback_failed")
    log.error.assert_called_once_with(
        "oauth_callback_failed",
        provider="auth0",
        reason=reason,
        error_class="RuntimeError",
    )
    assert EMAIL not in repr(log.mock_calls)
    assert len(providers.token_exchanges()) == 1
    assert _counts() == counts


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("step", "reason"),
    [
        ("identity", "identity_verification_failed"),
        ("profile", "profile_exchange_failed"),
    ],
)
def test_google_identity_and_profile_unexpected_faults_log_step_reason(
    providers, owner, step, reason
):
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    counts = _counts()
    if step == "identity":
        patcher = patch.object(
            views, "verify_google_id_token", side_effect=RuntimeError(EMAIL)
        )
    else:
        providers.google_name = None
        patcher = patch.object(views.requests, "get", side_effect=RuntimeError(EMAIL))
    with patcher, patch.object(views, "logger") as log:
        response = _callback(client, "google", state)
    _assert_refused(response, reason_code="oauth_callback_failed")
    log.error.assert_called_once_with(
        "oauth_callback_failed",
        provider="auth0",
        reason=reason,
        error_class="RuntimeError",
    )
    assert EMAIL not in repr(log.mock_calls)
    assert len(providers.token_exchanges()) == 1
    assert _counts() == counts


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_callback_without_session_cookie_gives_uniform_answer_for_unknown_expired_and_live_state(
    providers, owner, monkeypatch, provider
):
    starter = APIClient()
    live_state = _start(starter, provider, providers)["state"]
    expired_state = _start(starter, provider, providers)["state"]
    unknown_state = "synthetic-unknown-state-never-issued"

    started = time.time()
    # Expire only expired_state while keeping live_state valid.
    expired_key = (
        "oauth_login_state:" + hashlib.sha256(expired_state.encode()).hexdigest()
    )
    expired_entry = cache.get(expired_key)
    assert isinstance(expired_entry, dict)
    expired_entry["expires_at"] = started - 1
    cache.set(expired_key, expired_entry, timeout=OAUTH_LOGIN_TTL_SECONDS)

    counts = _counts()
    answers = {}
    for label, candidate in (
        ("unknown", unknown_state),
        ("expired", expired_state),
        ("live", live_state),
    ):
        cookieless = APIClient()
        with patch.object(oauth_state, "logger") as store:
            response = _callback(cookieless, provider, candidate)
        store.info.assert_called_once_with(
            "oauth_state_refused", provider=provider, reason="browser_mismatch"
        )
        _assert_refused(response, reason_code=_failed_code(provider))
        answers[label] = (response.status_code, response["Location"])

    assert answers["unknown"] == answers["expired"] == answers["live"]
    assert providers.token_exchanges() == []
    assert _counts() == counts


REFUSALS = ["missing", "blank", "forged", "other-browser", "expired", "other-provider"]


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("case", REFUSALS)
def test_callback_this_browser_did_not_start_is_refused_before_token_exchange(
    providers, owner, monkeypatch, caplog, provider, case
):
    client = APIClient()
    state = _start(client, provider, providers)["state"]
    if case == "missing":
        state = None
    elif case == "blank":
        state = ""
    elif case == "forged":
        state = "synthetic-forged-state-value-not-issued-here"
    elif case == "other-browser":
        # Another browser, which started a sign-in of its own, presents this
        # browser's state.
        client = APIClient()
        _start(client, provider, providers)
    elif case == "expired":
        started = time.time()
        monkeypatch.setattr(
            oauth_state, "_now", lambda: started + OAUTH_LOGIN_TTL_SECONDS + 1
        )
    elif case == "other-provider":
        # A state this browser started for another provider.
        other = PROVIDERS[(PROVIDERS.index(provider) + 1) % len(PROVIDERS)]
        state = _start(client, other, providers)["state"]
    counts = _counts()
    with (
        patch.object(views, "logger", wraps=views.logger) as log,
        patch.object(oauth_state, "logger", wraps=oauth_state.logger) as store,
    ):
        response = _callback(client, provider, state)
    if provider == "google" and case in {"expired", "forged"}:
        reason = "state_expired" if case == "expired" else "state_unknown"
        _assert_refused(response, START_AGAIN, reason)
        store.info.assert_called_once_with(
            "oauth_state_refused", provider="google", reason=reason
        )
        log.warning.assert_called_once_with(
            "oauth_callback_denied", provider="auth0", reason=reason
        )
        log.error.assert_not_called()
    else:
        _assert_refused(response, reason_code=_failed_code(provider))
        if provider == "google":
            log.error.assert_called_once_with(
                "oauth_callback_failed", provider="auth0", reason="state_refused"
            )
    assert providers.token_exchanges() == []
    assert _counts() == counts
    if state:
        assert state not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("cookie", ["none", "other-browser"])
def test_expired_state_from_another_browser_gets_the_browser_refusal(
    providers, monkeypatch, provider, cookie
):
    client = APIClient()
    state = _start(client, provider, providers)["state"]
    other = APIClient()
    if cookie == "other-browser":
        # A browser holding a cookie of its own, from a sign-in it started.
        _start(other, provider, providers)

    def refusal(browser):
        request = RequestFactory().get(reverse(CALLBACKS[provider]))
        request.COOKIES = {
            name: morsel.value for name, morsel in browser.cookies.items()
        }
        with pytest.raises(OAuthStateRefused) as refused:
            consume_oauth_login(request, provider, state)
        return str(refused.value)

    started = time.time()
    monkeypatch.setattr(
        oauth_state, "_now", lambda: started + OAUTH_LOGIN_TTL_SECONDS + 1
    )
    # The browser that started the sign-in is told the state expired.
    assert refusal(client) == "state_expired"
    # Any other browser is refused for not holding the cookie, whatever the
    # state's age, so it cannot tell an expired state from a current one.
    assert refusal(other) == "browser_mismatch"
    with patch.object(oauth_state, "logger") as store:
        response = _callback(other, provider, state)
    store.info.assert_called_once_with(
        "oauth_state_refused", provider=provider, reason="browser_mismatch"
    )
    _assert_refused(response, reason_code=_failed_code(provider))
    assert providers.token_exchanges() == []


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_replayed_state_is_refused_before_token_exchange(providers, owner, provider):
    client = APIClient()
    state = _start(client, provider, providers)["state"]
    _signed_in(_callback(client, provider, state))
    assert len(providers.token_exchanges()) == 1
    counts = _counts()
    # The same browser, the same state and code: the state is already used.
    with patch.object(views, "logger") as log:
        response = _callback(client, provider, state)
    if provider == "google":
        # A completed sign-in removes its stored entry, so the state is unknown.
        _assert_refused(response, START_AGAIN, "state_unknown")
        log.warning.assert_called_once_with(
            "oauth_callback_denied", provider="auth0", reason="state_unknown"
        )
        log.error.assert_not_called()
    else:
        _assert_refused(response)
    assert len(providers.token_exchanges()) == 1
    assert _counts() == counts


@pytest.mark.django_db
def test_two_callbacks_for_one_state_complete_at_most_once(providers, owner):
    # Two callbacks that both read the stored sign-in before either removes
    # it: only the first to claim the state continues.
    client = APIClient()
    state = _start(client, "google", providers)["state"]
    key = "oauth_login_state:" + hashlib.sha256(state.encode()).hexdigest()
    stored = cache.get(key)
    assert stored is not None
    _signed_in(_callback(client, "google", state))
    cache.set(key, stored, timeout=OAUTH_LOGIN_TTL_SECONDS)
    counts = _counts()
    with (
        patch.object(views, "logger") as log,
        patch.object(oauth_state, "logger") as store,
    ):
        _assert_refused(_callback(client, "google", state), START_AGAIN, "state_used")
    store.info.assert_called_once_with(
        "oauth_state_refused", provider="google", reason="state_used"
    )
    log.warning.assert_called_once_with(
        "oauth_callback_denied", provider="auth0", reason="state_used"
    )
    log.error.assert_not_called()
    assert len(providers.token_exchanges()) == 1
    assert _counts() == counts


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_state_shown_to_another_browser_still_completes_in_its_own(
    providers, owner, provider
):
    started = APIClient()
    state = _start(started, provider, providers)["state"]
    _assert_refused(
        _callback(APIClient(), provider, state), reason_code=_failed_code(provider)
    )
    assert providers.token_exchanges() == []
    # The refusal did not use the state up for the browser that started it.
    _signed_in(_callback(started, provider, state))
    assert len(providers.token_exchanges()) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(("env_type", "base_url", "name"), COOKIE_MODES)
def test_sign_ins_started_in_two_tabs_of_one_browser_both_complete(
    providers, owner, settings, env_type, base_url, name
):
    settings.ENV_TYPE = env_type
    settings.BASE_URL = base_url
    assert browser_cookie_name() == name
    client = APIClient()
    first = _start(client, "google", providers)["state"]
    value = client.cookies[name].value
    second = _start(client, "github", providers)["state"]
    # The second start keeps the browser's cookie, so the first still matches.
    assert client.cookies[name].value == value
    _signed_in(_callback(client, "github", second))
    _signed_in(_callback(client, "google", first))
    assert len(providers.token_exchanges()) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_secure_start_does_not_reuse_a_stale_plain_cookie(
    providers, owner, settings, provider
):
    settings.ENV_TYPE = "production"
    settings.BASE_URL = HTTPS_BASE_URL
    client = APIClient()
    # A well-formed plain cookie, left from an http setup or set by another
    # subdomain. A Secure-mode start reads only the __Host- name, so it issues
    # a new value instead of reusing this one.
    stale = "synthetic_stale_" + "0" * 27
    assert len(stale) == 43
    client.cookies[OAUTH_BROWSER_COOKIE] = stale
    state = _start(client, provider, providers)["state"]
    issued = client.cookies[OAUTH_BROWSER_COOKIE_SECURE].value
    assert issued != stale
    assert client.cookies[OAUTH_BROWSER_COOKIE].value == stale
    _signed_in(_callback(client, provider, state))
    assert len(providers.token_exchanges()) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["google", "github"])
def test_onboarding_token_round_trips_with_the_state(providers, monkeypatch, provider):
    org = Organization.objects.create(name="Synthetic Marketplace")
    account = GCPMarketplaceAccount.objects.create(
        procurement_account_id="synthetic-procurement-account",
        organization=org,
    )
    token = marketplace._mint_onboarding_token(account)
    # Only the procurement calls and post-registration jobs are replaced.
    monkeypatch.setattr(
        marketplace.gcp_procurement, "get_account", lambda _: {"approvals": []}
    )
    monkeypatch.setattr(
        marketplace.gcp_procurement, "iter_entitlements", lambda **_: iter(())
    )
    monkeypatch.setattr(marketplace, "process_post_registration", lambda *_: None)
    providers.email = MARKETPLACE_EMAIL
    organizations_before = Organization.objects.count()
    client = APIClient()
    query = _start(client, provider, providers, onboarding_token=token)
    # The onboarding token stays on the server; only the random state travels.
    assert token not in json.dumps(query)
    signed_in = _signed_in(_callback(client, provider, query["state"]))
    assert signed_in["is_new_user"] == ["true"]
    user = User.objects.get(email=MARKETPLACE_EMAIL)
    assert user.organization_id == org.id
    # The new user joins the marketplace organization; no other one is made.
    assert Organization.objects.count() == organizations_before
    account.refresh_from_db()
    assert account.approved_at is not None


@pytest.mark.django_db
def test_microsoft_sign_in_still_declines_an_onboarding_token(providers):
    response = APIClient().get(
        LOGIN_PATH,
        {"provider": "microsoft", "onboarding_token": "synthetic-onboarding-token"},
    )
    assert response.status_code == 400
    assert browser_cookie_name() not in response.cookies


@pytest.mark.django_db
@pytest.mark.parametrize(
    "nonce", ["matching", "wrong", "missing", "non-string", "other-sign-in"]
)
def test_microsoft_id_token_must_carry_the_sign_in_nonce(providers, owner, nonce):
    client = APIClient()
    query = _start(client, "microsoft", providers)
    if nonce == "wrong":
        providers.nonce = "synthetic-wrong-nonce"
    elif nonce == "missing":
        providers.nonce = None
    elif nonce == "non-string":
        providers.nonce = 12345
    elif nonce == "other-sign-in":
        # The nonce of another sign-in this browser started.
        other = start_oauth_login(client, "microsoft")
        assert other["nonce"] != query["nonce"]
        providers.nonce = other["nonce"]
    counts = _counts()
    response = _callback(client, "microsoft", query["state"])
    if nonce == "matching":
        _signed_in(response)
        link = MicrosoftIdentityLink.objects.get(
            tenant_id=DIRECTORY, object_id=OBJECT_ID
        )
        assert link.user == owner
    else:
        _assert_refused(response)
        assert _counts() == counts
    # The nonce is in the ID token, so it is checked after the code exchange.
    assert len(providers.token_exchanges()) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("failing_step", ["encrypt", "cache"])
def test_oauth_token_issue_rolls_back_on_encrypt_or_cache_failure(
    providers, owner, monkeypatch, provider, failing_step
):
    client = APIClient()
    query = _start(client, provider, providers)
    before_active = AuthToken.objects.filter(is_active=True).count()

    if failing_step == "encrypt":
        monkeypatch.setattr(
            views,
            "generate_encrypted_message",
            lambda _payload: (_ for _ in ()).throw(RuntimeError("encrypt boom")),
        )
    else:
        real_set = views.cache.set

        def fail_token_cache(key, *args, **kwargs):
            if str(key).startswith("access_token_"):
                raise RuntimeError("cache boom")
            return real_set(key, *args, **kwargs)

        monkeypatch.setattr(views.cache, "set", fail_token_cache)

    response = _callback(client, provider, query["state"])
    assert response.status_code == 302
    redirect_query = parse_qs(urlparse(response["Location"]).query)
    assert redirect_query["denied"] == ["true"]
    assert "sso_code" not in redirect_query
    assert AuthToken.objects.filter(is_active=True).count() == before_active


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_error_with_code_is_refused_and_consumes_state_across_all_providers(
    providers, owner, provider
):
    client = APIClient()
    query = _start(client, provider, providers)
    counts = _counts()

    response = client.get(
        reverse(CALLBACKS[provider]),
        {"error": "access_denied", "code": CODE, "state": query["state"]},
    )
    assert response.status_code == 302
    assert parse_qs(urlparse(response["Location"]).query)["denied"] == ["true"]
    assert len(providers.token_exchanges()) == 0
    assert _counts() == counts

    # State was consumed by the refused error-with-code callback.
    replay = _callback(client, provider, query["state"])
    assert replay.status_code == 302
    assert parse_qs(urlparse(replay["Location"]).query)["denied"] == ["true"]
    assert len(providers.token_exchanges()) == 0
    assert _counts() == counts


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_work_email_required_uses_fixed_message_and_reason_code(
    providers, monkeypatch, provider
):
    client = APIClient()
    query = _start(client, provider, providers)
    counts = _counts()

    def raise_work_email(*_args, **_kwargs):
        raise WorkEmailRequired("synthetic")

    if provider == "microsoft":
        monkeypatch.setattr(views, "first_signup", raise_work_email)
        providers.email = "new-ms-user@example.test"
    else:
        monkeypatch.setattr(views, "resolve_sso_user", raise_work_email)

    response = _callback(client, provider, query["state"])
    assert response.status_code == 302
    redirect_query = parse_qs(urlparse(response["Location"]).query)
    assert redirect_query["denied"] == ["true"]
    assert (
        urlsafe_base64_decode(redirect_query["reason"][0])
        == WORK_EMAIL_REQUIRED_MESSAGE.encode()
    )
    assert redirect_query["reason_code"] == ["work_email_required"]
    assert _counts() == counts


@pytest.mark.django_db
@pytest.mark.parametrize("provider", PROVIDERS)
def test_blocked_email_domain_gets_the_generic_refusal_across_all_providers(
    providers, monkeypatch, provider
):
    client = APIClient()
    query = _start(client, provider, providers)
    counts = _counts()

    def raise_blocked(*_args, **_kwargs):
        raise EmailDomainBlocked("synthetic")

    if provider == "microsoft":
        monkeypatch.setattr(views, "first_signup", raise_blocked)
        providers.email = "new-ms-user@example.test"
    else:
        monkeypatch.setattr(views, "resolve_sso_user", raise_blocked)

    response = _callback(client, provider, query["state"])
    assert response.status_code == 302
    redirect_query = parse_qs(urlparse(response["Location"]).query)
    assert redirect_query["denied"] == ["true"]
    assert (
        urlsafe_base64_decode(redirect_query["reason"][0])
        == views.OAUTH_FAILED_MESSAGE.encode()
    )
    assert redirect_query["reason_code"] == ["oauth_callback_failed"]
    assert _counts() == counts
