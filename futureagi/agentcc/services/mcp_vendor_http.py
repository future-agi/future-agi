"""Bounded, no-redirect partner transport with fixed-code failures."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import structlog

from agentcc.services import mcp_safe_fetch

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Revocation:
    outcome: str
    reason: str = ""


class VendorUnavailable(Exception):
    def __init__(self) -> None:
        super().__init__("vendor_unavailable")


def reference(value: object) -> str:
    """Validate and return an opaque partner identifier."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise VendorUnavailable()
    return value


def origin(url: object) -> tuple[str, str, int]:
    """Extract a normalized (scheme, host, port) tuple from a strict HTTP(S) URL."""
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 4096
        or any(ord(char) <= 32 for char in url)
    ):
        raise VendorUnavailable()
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise VendorUnavailable()
        return (
            parsed.scheme,
            parsed.hostname.lower(),
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
    except (TypeError, ValueError):
        raise VendorUnavailable() from None


def connect_link(url: object, hosts: frozenset[str]) -> str:
    """Verify that a partner connect URL uses HTTPS on port 443 and an allowed host."""
    scheme, host, port = origin(url)
    if scheme != "https" or host not in hosts or port != 443:
        raise VendorUnavailable()
    assert isinstance(url, str)
    return url


def fetch(
    base: str,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
    form: dict[str, str] | None = None,
) -> mcp_safe_fetch.FetchResponse:
    """Execute a bounded, SSRF-safe, non-redirecting partner HTTP request."""
    try:
        return mcp_safe_fetch.fetch(
            base.rstrip("/") + path,
            method=method,
            headers=headers,
            json_body=body,
            data=form,
            max_bytes=64 * 1024,
            timeout=5,
            allow_redirects=False,
        )
    except (mcp_safe_fetch.EgressRefused, OSError, ValueError, RuntimeError):
        logger.warning("mcp_vendor_http_failed", method=method, path=path)
        raise VendorUnavailable() from None


def object_body(
    response: mcp_safe_fetch.FetchResponse,
    statuses: tuple[int, ...] = (200,),
) -> dict[str, object]:
    """Parse a JSON object body from a partner response matching allowed statuses."""
    if response.status not in statuses:
        raise VendorUnavailable()
    try:
        parsed = response.json()
        if not isinstance(parsed, dict):
            raise VendorUnavailable()
        return parsed
    except (ValueError, UnicodeError):
        raise VendorUnavailable() from None


def revocation_status(status: int, success: tuple[int, ...] = (200, 204)) -> Revocation:
    """Map an HTTP status code from a partner revocation call to a Revocation outcome."""
    if status in success:
        return Revocation("confirmed")
    if status in (408, 429) or status >= 500 or status < 400:
        return Revocation("pending", "vendor_unavailable")
    return Revocation("unconfirmed", f"http_{status}")
