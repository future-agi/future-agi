"""Tie each social sign-in callback to a sign-in the same browser started.

The sign-in page asks /saml2_auth/login/ for the provider's authorize URL.
That response puts a random ``state`` (and, for Microsoft, an OpenID Connect
``nonce``) in the URL and sets an HttpOnly cookie holding a random browser
value. The server keeps, under a hash of the state: the provider, a hash of
the browser value, the nonce, any Marketplace onboarding token and whether the
page that started the sign-in redeems a one-time code (``page_redeems_code``).

A callback completes a sign-in only when its state was issued here, for the
same provider, less than OAUTH_LOGIN_TTL_SECONDS ago, the browser presents the
matching cookie, and the state has not been used before. All of this is
checked before the authorization code is exchanged.
"""

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.core.cache import cache

from accounts.middleware.refresh_cookie import TOKEN_TRANSPORT_HEADER

logger = structlog.get_logger(__name__)

# What the sign-in page sends in TOKEN_TRANSPORT_HEADER when it starts a sign-in
# and will redeem a one-time code. A page loaded before codes sends no header.
TOKEN_TRANSPORT_CODE = "code"
# Long enough to pick an account and approve consent at the provider.
OAUTH_LOGIN_TTL_SECONDS = 600
# Where the cookie is Secure (BASE_URL is https) it carries the __Host- prefix,
# so browsers accept it only from this host itself (Secure, Path=/, no Domain):
# another subdomain cannot set it. The plain name is used only over http.
OAUTH_BROWSER_COOKIE = "fai_oauth_b"
OAUTH_BROWSER_COOKIE_SECURE = "__Host-fai_oauth_b"
SAML_BINDER_COOKIE_PREFIX = "fai_saml_b_"
SAML_BINDER_COOKIE_PREFIX_SECURE = "__Host-fai_saml_b_"
# Path=/ so the cookie is also sent when the API is published under a path
# prefix (for example /api/saml2_auth/...).
OAUTH_COOKIE_PATH = "/"

_STATE_KEY_PREFIX = "oauth_login_state:"
_USED_KEY_PREFIX = "oauth_login_state_used:"
# secrets.token_urlsafe(32) is 43 URL-safe characters.
_BROWSER_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_STATE_LENGTH = 128


class OAuthStateRefused(Exception):
    """The callback does not belong to a sign-in this browser started."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _cookie_secure():
    """Secure exactly when the API's public URL is https.

    BASE_URL is where the provider sends the browser back
    (settings.*_CALLBACK_URL), so this is the scheme the browser uses for the
    callback whatever ENV_TYPE says: an http self-host gets a cookie it can
    keep. Starting and checking a sign-in both read it, so they always agree
    on the cookie's name.
    """
    return urlsplit(settings.BASE_URL or "").scheme.lower() == "https"


def cookie_secure():
    """Whether sign-in cookies are Secure (the API's public URL is https)."""
    return _cookie_secure()


def cookie_path():
    """The Path sign-in cookies use, so they work under a path prefix."""
    return OAUTH_COOKIE_PATH


def browser_cookie_name():
    """The browser cookie's name in this environment."""
    return OAUTH_BROWSER_COOKIE_SECURE if _cookie_secure() else OAUTH_BROWSER_COOKIE


def saml_binder_cookie_prefix():
    """The SAML binder cookie prefix in this environment."""
    return (
        SAML_BINDER_COOKIE_PREFIX_SECURE
        if _cookie_secure()
        else SAML_BINDER_COOKIE_PREFIX
    )


def saml_binder_cookie_name(attempt_id):
    """The SAML binder cookie name for a login attempt in this environment."""
    return f"{saml_binder_cookie_prefix()}{attempt_id.hex[:16]}"


@dataclass(frozen=True)
class OAuthLoginStart:
    state: str
    nonce: str
    browser_value: str

    def set_cookie(self, response):
        response.set_cookie(
            browser_cookie_name(),
            self.browser_value,
            max_age=OAUTH_LOGIN_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=_cookie_secure(),
            path=OAUTH_COOKIE_PATH,
        )


@dataclass(frozen=True)
class OAuthLogin:
    nonce: str
    onboarding_token: str | None
    redeems_code: bool = False


def page_redeems_code(request) -> bool:
    """Whether the page starting this sign-in redeems a one-time code.

    Read only from the request that starts a sign-in, and kept with that
    sign-in on the server; the provider's redirect cannot change it.
    """
    value: str = request.headers.get(TOKEN_TRANSPORT_HEADER, "")
    return value.strip().lower() == TOKEN_TRANSPORT_CODE


def _now():
    return time.time()


def _random_value():
    return secrets.token_urlsafe(32)


def new_nonce():
    return _random_value()


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def begin_oauth_login(request, provider, onboarding_token=""):
    """Record a new sign-in for ``provider`` and return its state and nonce.

    The caller puts ``state`` (and ``nonce`` for Microsoft) in the authorize
    URL and calls ``set_cookie`` on its response. A browser that already holds
    a well-formed cookie keeps it, so two sign-ins started in two tabs of the
    same browser both complete.
    """
    browser_value = request.COOKIES.get(browser_cookie_name(), "")
    if not _BROWSER_VALUE.fullmatch(browser_value):
        browser_value = _random_value()
    state = _random_value()
    nonce = new_nonce() if provider == "microsoft" else ""
    cache.set(
        _STATE_KEY_PREFIX + _digest(state),
        {
            "provider": provider,
            "browser_hash": _digest(browser_value),
            "nonce": nonce,
            "onboarding_token": onboarding_token or "",
            "redeems_code": page_redeems_code(request),
            "expires_at": _now() + OAUTH_LOGIN_TTL_SECONDS,
        },
        timeout=OAUTH_LOGIN_TTL_SECONDS + 60,
    )
    return OAuthLoginStart(state=state, nonce=nonce, browser_value=browser_value)


def _refuse(provider, reason):
    # reason is a fixed code; the state and cookie values stay out of logs.
    logger.info("oauth_state_refused", provider=provider, reason=reason)
    raise OAuthStateRefused(reason)


def consume_oauth_login(request, provider, state):
    """Check a callback's state against this browser and use it up.

    Returns the sign-in's nonce, onboarding token and whether its page redeems
    a one-time code. Raises OAuthStateRefused when the state is missing,
    unknown, expired, for another provider, from another browser, or already
    used.
    """
    if not isinstance(state, str) or not state or len(state) > _MAX_STATE_LENGTH:
        _refuse(provider, "state_missing")
    # Require the browser cookie before reading the cache, so a requester
    # without the session cookie gets the same refusal for unknown, expired,
    # and live sign-in states.
    browser_value = request.COOKIES.get(browser_cookie_name(), "")
    if not browser_value:
        _refuse(provider, "browser_mismatch")
    digest = _digest(state)
    entry = cache.get(_STATE_KEY_PREFIX + digest)
    if not isinstance(entry, dict):
        _refuse(provider, "state_unknown")
    if entry.get("provider") != provider:
        _refuse(provider, "provider_mismatch")
    # The browser is checked before the state's age, so a browser without this
    # sign-in's cookie gets the same refusal whether or not the state expired.
    if not hmac.compare_digest(_digest(browser_value), entry.get("browser_hash", "")):
        _refuse(provider, "browser_mismatch")
    if not _now() < entry.get("expires_at", 0):
        _refuse(provider, "state_expired")
    # Only the first callback to claim the state may continue, even when two
    # arrive at once.
    if not cache.add(_USED_KEY_PREFIX + digest, True, timeout=OAUTH_LOGIN_TTL_SECONDS):
        _refuse(provider, "state_used")
    cache.delete(_STATE_KEY_PREFIX + digest)
    return OAuthLogin(
        nonce=entry.get("nonce") or "",
        onboarding_token=entry.get("onboarding_token") or None,
        # Absent for a sign-in the previous release started during a rollout.
        redeems_code=entry.get("redeems_code") is True,
    )
