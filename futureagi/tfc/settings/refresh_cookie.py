"""Settings for the browser's refresh-token cookie.

The cookie and its rules live in accounts/middleware/refresh_cookie.py. This
module only adds that middleware and its request header to the settings, and
reads the cookie options from the environment:

- FI_REFRESH_COOKIE_SAMESITE: Lax (default), Strict or None. A UI and API on
  different sites need None, which also makes the cookie Secure.
- FI_REFRESH_COOKIE_DOMAIN: the cookie's Domain; unset keeps it on the API host.
- FI_REFRESH_COOKIE_PATH: the path the browser reaches the API's accounts
  routes on. Unset, it is read from each request (/accounts/, or
  /api/accounts/ behind a proxy that keeps an /api prefix).
"""

import os
from collections.abc import Iterable, Mapping
from typing import NamedTuple

REFRESH_COOKIE_MIDDLEWARE = (
    "accounts.middleware.refresh_cookie.RefreshTokenCookieMiddleware"
)
CORS_MIDDLEWARE = "corsheaders.middleware.CorsMiddleware"
# Lower case, as django-cors-headers compares it.
TOKEN_TRANSPORT_HEADER = "x-fi-token-transport"

SAMESITE_VALUES = {"lax": "Lax", "strict": "Strict", "none": "None"}


class RefreshCookieOptions(NamedTuple):
    samesite: str
    domain: str | None
    path: str | None


def with_refresh_cookie_middleware(middleware: Iterable[str]) -> list[str]:
    """Return ``middleware`` with the refresh-cookie middleware placed just
    before (outside) CorsMiddleware, so it sees the CORS headers of every
    response, preflights included."""
    items = [entry for entry in middleware if entry != REFRESH_COOKIE_MIDDLEWARE]
    index = items.index(CORS_MIDDLEWARE) if CORS_MIDDLEWARE in items else 0
    items.insert(index, REFRESH_COOKIE_MIDDLEWARE)
    return items


def with_token_transport_header(headers: Iterable[str]) -> tuple[str, ...]:
    """Return the CORS request headers with the token-transport header added."""
    items = tuple(headers)
    if TOKEN_TRANSPORT_HEADER in (header.lower() for header in items):
        return items
    return (*items, TOKEN_TRANSPORT_HEADER)


def refresh_cookie_options(
    environ: Mapping[str, str] | None = None,
) -> RefreshCookieOptions:
    """Read the cookie options; an unknown SameSite value falls back to Lax."""
    if environ is None:
        environ = os.environ
    samesite = SAMESITE_VALUES.get(
        (environ.get("FI_REFRESH_COOKIE_SAMESITE") or "").strip().lower(), "Lax"
    )
    domain = (environ.get("FI_REFRESH_COOKIE_DOMAIN") or "").strip() or None
    path = (environ.get("FI_REFRESH_COOKIE_PATH") or "").strip() or None
    if path is not None:
        path = f"/{path.strip('/')}/".replace("//", "/")
    return RefreshCookieOptions(samesite=samesite, domain=domain, path=path)
