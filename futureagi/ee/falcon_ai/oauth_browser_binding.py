"""Browser-binding cookie helpers for Falcon AI MCP connector OAuth flows."""

import hashlib
import re
import secrets
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache

OAUTH_BROWSER_COOKIE = "fai_mcp_conn_b"
OAUTH_BROWSER_COOKIE_SECURE = "__Host-fai_mcp_conn_b"
_OAUTH_BROWSER_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
OAUTH_BROWSER_BINDING_TTL_SECONDS = 600
OAUTH_BROWSER_MISMATCH_MESSAGE = (
    "Authentication must be completed in the same browser that started it."
)


def oauth_cookie_secure() -> bool:
    return urlsplit(getattr(settings, "BASE_URL", "") or "").scheme.lower() == "https"


def oauth_browser_cookie_name() -> str:
    return (
        OAUTH_BROWSER_COOKIE_SECURE if oauth_cookie_secure() else OAUTH_BROWSER_COOKIE
    )


def _oauth_binding_cache_key(connector_id, state: str) -> str:
    state_digest = hashlib.sha256(state.encode("utf-8")).hexdigest()
    return f"falcon-mcp-oauth-browser:{connector_id}:{state_digest}"


def bind_oauth_browser(
    connector_id, state: str, browser_value: str | None = None
) -> str:
    if not browser_value or not _OAUTH_BROWSER_VALUE_RE.fullmatch(browser_value):
        browser_value = secrets.token_urlsafe(32)
    browser_hash = hashlib.sha256(browser_value.encode("utf-8")).hexdigest()
    cache.set(
        _oauth_binding_cache_key(connector_id, state),
        browser_hash,
        timeout=OAUTH_BROWSER_BINDING_TTL_SECONDS,
    )
    return browser_value


def consume_oauth_browser_binding(connector_id, state: str, cookie_value: str) -> bool:
    binding_key = _oauth_binding_cache_key(connector_id, state)
    expected_hash = cache.get(binding_key)
    presented_hash = (
        hashlib.sha256(cookie_value.encode("utf-8")).hexdigest() if cookie_value else ""
    )
    if (
        not expected_hash
        or not presented_hash
        or not secrets.compare_digest(presented_hash, expected_hash)
    ):
        return False
    cache.delete(binding_key)
    return True
