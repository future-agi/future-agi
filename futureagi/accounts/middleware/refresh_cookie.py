"""Keep the web app's refresh token in an HttpOnly cookie, ``fi_refresh``.

The web app asks for this with the header ``X-FI-Token-Transport: cookie`` on
the calls that start, renew or end a session: sign-in, sign-up, accepting an
invitation, passkey sign-in, the two-factor verifications, refresh and logout.
SDK, CLI and API clients never send the header and keep the refresh token in
the JSON body, unchanged.

For a POST under /accounts/ with that header:

- The Origin must be a trusted app origin (``is_trusted_origin``); anything
  else gets 403 before the view runs. A cross-site form cannot send the header
  without a CORS preflight, so the header and the Origin check together are
  the CSRF protection for the cookie. ``CORS_ALLOW_ALL_ORIGINS`` is never taken
  as trust.
- A 2xx JSON response that carries ``refresh``, at the top level or under
  ``result``, has it removed; it is set as the cookie instead. The cookie
  lasts as long as a refresh token is accepted when the user chose "remember
  me", and is a session cookie otherwise.
- A refresh without ``refresh`` in its body uses the cookie's value
  (``cookie_refresh_token``). A refresh that still sends one in its body, a
  session from before the cookie, also moves it into the cookie.
- Logout always clears the cookie, whatever the view answers.

A preflight that asks to send the header from an untrusted origin loses
``Access-Control-Allow-Credentials``, so the browser does not send cookies.
"""

import json
import re
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit

import structlog
from django.conf import settings
from django.core.exceptions import DisallowedHost, ValidationError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.http.request import RawPostDataException, split_domain_port
from rest_framework.exceptions import AuthenticationFailed

from tfc.utils.api_errors import build_error_envelope

logger = structlog.get_logger(__name__)

REFRESH_COOKIE_NAME = "fi_refresh"
TOKEN_TRANSPORT_HEADER = "X-FI-Token-Transport"
TOKEN_TRANSPORT_COOKIE = "cookie"
# The refresh view refuses a refresh token older than 30 days.
REFRESH_COOKIE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60

ACCOUNTS_PREFIX = "/accounts/"
API_PREFIX = "/api"
REFRESH_PATH = "/accounts/token/refresh/"
LOGOUT_PATH = "/accounts/logout/"

ORIGIN_REFUSED_CODE = "token_transport_origin_refused"
SameSite = Literal["Lax", "Strict", "None"]
_COOKIE_REFRESH_ATTR = "fi_cookie_refresh_token"


def cookie_refresh_token(request: Any) -> str:
    """The refresh token this middleware took from the cookie for ``request``.

    Empty unless the request is a refresh from a trusted origin that asked for
    the cookie and sent no refresh token in its body.
    """
    value = getattr(request, _COOKIE_REFRESH_ATTR, "")
    return value if isinstance(value, str) else ""


def _setting_list(name: str) -> list[str]:
    value = getattr(settings, name, None) or []
    if isinstance(value, str):
        value = [value]
    return [str(entry).strip() for entry in value if str(entry).strip()]


def _matches_origin(origin: SplitResult, entry: str) -> bool:
    """Compare an origin with a configured origin, which may use Django's
    ``scheme://*.example.com`` wildcard form."""
    allowed = urlsplit(entry)
    if allowed.scheme.lower() != origin.scheme.lower() or not allowed.netloc:
        return False
    netloc = origin.netloc.lower()
    allowed_netloc = allowed.netloc.lower()
    if allowed_netloc.startswith("*."):
        return netloc.endswith(allowed_netloc[1:])
    return netloc == allowed_netloc


def _request_hostname(request: HttpRequest) -> str:
    try:
        host = request.get_host()
    except DisallowedHost:
        return ""
    domain, _port = split_domain_port(host)
    return domain.lower()


def is_trusted_origin(request: HttpRequest, origin: str) -> bool:
    """Return True for an origin the web app is served from.

    Trusted: the API's own host on any port (Standalone serves the UI on 3000
    and the API on 8000), CORS_ALLOWED_ORIGINS (and CORS_ORIGIN_WHITELIST),
    CORS_ALLOWED_ORIGIN_REGEXES (and CORS_ORIGIN_REGEX_WHITELIST),
    CSRF_TRUSTED_ORIGINS, APP_BASE_URL and FRONTEND_BASE_URL. A missing or
    opaque ("null") Origin is not trusted.
    """
    parts = urlsplit((origin or "").strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return False
    host = _request_hostname(request)
    if host and parts.hostname.lower() == host:
        return True
    entries = [
        *_setting_list("CORS_ALLOWED_ORIGINS"),
        *_setting_list("CORS_ORIGIN_WHITELIST"),
        *_setting_list("CSRF_TRUSTED_ORIGINS"),
        *_setting_list("APP_BASE_URL"),
        *_setting_list("FRONTEND_BASE_URL"),
    ]
    if any(_matches_origin(parts, entry) for entry in entries):
        return True
    normalized = f"{parts.scheme}://{parts.netloc}"
    for pattern in (
        *_setting_list("CORS_ALLOWED_ORIGIN_REGEXES"),
        *_setting_list("CORS_ORIGIN_REGEX_WHITELIST"),
    ):
        try:
            if re.match(pattern, normalized):
                return True
        except re.error:
            continue
    return False


def _wants_cookie_transport(request: HttpRequest) -> bool:
    value = request.headers.get(TOKEN_TRANSPORT_HEADER, "")
    return value.strip().lower() == TOKEN_TRANSPORT_COOKIE


def _preflight_asks_for_transport(request: HttpRequest) -> bool:
    requested = request.headers.get("Access-Control-Request-Headers", "")
    names = {name.strip().lower() for name in requested.split(",")}
    return TOKEN_TRANSPORT_HEADER.lower() in names


def _body_refresh_token(request: HttpRequest) -> str:
    """The refresh token in a JSON request body, or ""."""
    if request.content_type != "application/json":
        return ""
    try:
        data = json.loads(request.body or b"{}")
    except (RawPostDataException, UnicodeDecodeError, ValueError):
        return ""
    value = data.get("refresh") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _take_refresh_token(response: HttpResponse) -> str:
    """Remove ``refresh`` from a JSON response and return its value."""
    if getattr(response, "streaming", False):
        return ""
    content_type = response.get("Content-Type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return ""
    try:
        data = json.loads(response.content)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    holders = [data]
    if isinstance(data.get("result"), dict):
        holders.append(data["result"])
    found = ""
    removed = False
    for holder in holders:
        if "refresh" not in holder:
            continue
        value = holder.pop("refresh")
        removed = True
        if not found and isinstance(value, str):
            found = value
    if not removed:
        return ""
    response.content = json.dumps(
        data, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    if response.has_header("Content-Length"):
        response["Content-Length"] = str(len(response.content))
    # Keep the DRF data in step with the body for anything that reads it later.
    payload = getattr(response, "data", None)
    if isinstance(payload, dict):
        payload.pop("refresh", None)
        if isinstance(payload.get("result"), dict):
            payload["result"].pop("refresh", None)
    return found


def _remember_me(refresh_token: str) -> bool:
    """Whether the refresh token's user chose "remember me" at sign-in."""
    from accounts.authentication import decrypt_message
    from accounts.models.user import User

    try:
        user_id = decrypt_message(refresh_token).get("user_id")
        config = (
            User.objects.filter(pk=user_id).values_list("config", flat=True).first()
            if user_id
            else None
        )
    except (AuthenticationFailed, TypeError, ValueError, ValidationError):
        # Not a refresh token of ours: a session cookie, as without "remember me".
        return False
    return isinstance(config, dict) and bool(config.get("remember_me"))


def _accounts_route(path_info: str) -> str:
    """The request's path with an /api prefix some proxies keep removed."""
    if path_info.startswith(API_PREFIX + ACCOUNTS_PREFIX):
        return path_info[len(API_PREFIX) :]
    return path_info


def _samesite() -> SameSite:
    value = getattr(settings, "FI_REFRESH_COOKIE_SAMESITE", "Lax")
    if value == "Strict":
        return "Strict"
    if value == "None":
        return "None"
    return "Lax"


def _cookie_options(request: HttpRequest) -> tuple[SameSite, str | None, str]:
    """SameSite, Domain and Path of the cookie. Without FI_REFRESH_COOKIE_PATH
    the path is the accounts prefix the browser used for this request."""
    samesite = _samesite()
    domain = getattr(settings, "FI_REFRESH_COOKIE_DOMAIN", None) or None
    path = getattr(settings, "FI_REFRESH_COOKIE_PATH", None)
    if not path:
        browser_path = request.path
        index = browser_path.find(ACCOUNTS_PREFIX)
        path = (
            browser_path[: index + len(ACCOUNTS_PREFIX)]
            if index >= 0
            else ACCOUNTS_PREFIX
        )
    return samesite, domain, path


def _is_secure(request: HttpRequest, origin: str) -> bool:
    """Secure unless the app and the API are both plain http (local dev or an
    install without TLS). Django does not trust a proxy's scheme header here,
    so the browser's Origin and X-Forwarded-Proto are read too."""
    forwarded = request.headers.get("X-Forwarded-Proto", "")
    return (
        request.is_secure()
        or forwarded.split(",")[0].strip().lower() == "https"
        or urlsplit(origin).scheme.lower() == "https"
    )


def _set_refresh_cookie(
    request: HttpRequest, response: HttpResponse, refresh_token: str, origin: str
) -> None:
    samesite, domain, path = _cookie_options(request)
    response.set_cookie(
        REFRESH_COOKIE_NAME,
        refresh_token,
        max_age=(
            REFRESH_COOKIE_MAX_AGE_SECONDS if _remember_me(refresh_token) else None
        ),
        path=path,
        domain=domain,
        # Browsers drop a SameSite=None cookie that is not Secure.
        secure=_is_secure(request, origin) or samesite == "None",
        httponly=True,
        samesite=samesite,
    )


def clear_refresh_cookie(request: HttpRequest, response: HttpResponse) -> None:
    """Delete ``fi_refresh`` with the options it was set with."""
    samesite, domain, path = _cookie_options(request)
    response.delete_cookie(
        REFRESH_COOKIE_NAME, path=path, domain=domain, samesite=samesite
    )


class RefreshTokenCookieMiddleware:
    """Move the web app's refresh token between the JSON body and the
    ``fi_refresh`` cookie; see the module docstring."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        path = _accounts_route(request.path_info)
        if not path.startswith(ACCOUNTS_PREFIX):
            return self.get_response(request)

        origin = request.headers.get("Origin", "")
        if request.method == "OPTIONS":
            response = self.get_response(request)
            if _preflight_asks_for_transport(request) and not is_trusted_origin(
                request, origin
            ):
                if response.has_header("Access-Control-Allow-Credentials"):
                    del response["Access-Control-Allow-Credentials"]
            return response

        if request.method != "POST" or not _wants_cookie_transport(request):
            return self.get_response(request)

        if not is_trusted_origin(request, origin):
            logger.warning("refresh_cookie_origin_refused", path=path)
            return JsonResponse(
                build_error_envelope(
                    "This origin cannot use the sign-in cookie.",
                    status_code=403,
                    code=ORIGIN_REFUSED_CODE,
                    error_type="permission_error",
                ),
                status=403,
            )

        body_refresh = ""
        if path == REFRESH_PATH:
            body_refresh = _body_refresh_token(request)
            if not body_refresh:
                setattr(
                    request,
                    _COOKIE_REFRESH_ATTR,
                    request.COOKIES.get(REFRESH_COOKIE_NAME, ""),
                )

        response = self.get_response(request)

        if path == LOGOUT_PATH:
            clear_refresh_cookie(request, response)
            return response
        if not 200 <= response.status_code < 300:
            return response
        refresh_token = _take_refresh_token(response) or body_refresh
        if refresh_token:
            _set_refresh_cookie(request, response, refresh_token, origin)
        return response
