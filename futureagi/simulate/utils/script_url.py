"""The script a script scenario is built from: checking and loading its URL.

The script is loaded through ``tfc.utils.ssrf_guard.safe_fetch``: the host is
resolved once, every address it resolves to must be public, the connection
goes to that address, and every redirect hop is checked the same way. The
body is read up to ``SCRIPT_MAX_BYTES`` within ``SCRIPT_FETCH_TIMEOUT_SECONDS``.

Whatever stops a script from loading, the caller sees the same outcome
(``None`` from ``fetch_script``, ``SCRIPT_UNAVAILABLE`` in ``script_info``).
The reason is logged here only, with the URL's query string left out.
"""

from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog

from tfc.utils.ssrf_guard import (
    HostNotResolved,
    IPClass,
    SsrfBlocked,
    classify_ip,
    safe_fetch,
)
from tfc.utils.ssrf_httpx import refuse_internal_name

logger = structlog.get_logger(__name__)

SCRIPT_URL_SCHEMES = ("http", "https")
SCRIPT_MAX_BYTES = 1024 * 1024
SCRIPT_FETCH_TIMEOUT_SECONDS = 30

SCRIPT_URL_NOT_ALLOWED = (
    "script_url must be an http(s) URL on a public host, without a user name "
    "or password."
)

SCRIPT_LOADED = "loaded"
SCRIPT_UNAVAILABLE = "unavailable"


class _ScriptNotLoaded(Exception):
    """A fetch that finished but gave no usable script."""

    def __init__(self, reason: str, status_code: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


def script_url_error(url: Any) -> str | None:
    """Why ``url`` cannot be a script URL, or None when it may be saved.

    Looks only at the URL as written (scheme, credentials, host name, an IP
    literal); nothing is resolved. The fetch checks the resolved address again
    every time, since a name can resolve differently later.
    """
    if not isinstance(url, str) or not url:
        return SCRIPT_URL_NOT_ALLOWED
    if "\\" in url or any(ord(char) < 33 or ord(char) == 127 for char in url):
        return SCRIPT_URL_NOT_ALLOWED
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on an invalid port
    except ValueError:
        return SCRIPT_URL_NOT_ALLOWED
    if parts.scheme.lower() not in SCRIPT_URL_SCHEMES:
        return SCRIPT_URL_NOT_ALLOWED
    if parts.username is not None or parts.password is not None:
        return SCRIPT_URL_NOT_ALLOWED
    if not host:
        return SCRIPT_URL_NOT_ALLOWED
    try:
        refuse_internal_name(host)
    except SsrfBlocked:
        return SCRIPT_URL_NOT_ALLOWED
    try:
        ip_class = classify_ip(host)
    except ValueError:
        return None  # a host name; its addresses are checked at fetch time
    if ip_class is not IPClass.PUBLIC:
        return SCRIPT_URL_NOT_ALLOWED
    return None


def loggable_url(url: Any) -> str:
    """``url`` without credentials, query string or fragment, for logs."""
    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, _ScriptNotLoaded):
        return exc.reason
    if isinstance(exc, HostNotResolved):
        return "unresolved"
    if isinstance(exc, SsrfBlocked):
        return "refused"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ValueError) and "byte limit" in str(exc):
        return "too_large"
    return "error"


def fetch_script(url: str | None) -> str | None:
    """The script text at ``url``, or None when it cannot be loaded.

    Never raises. A refused address, a name that does not resolve, a timeout,
    a non-2xx answer, a body over ``SCRIPT_MAX_BYTES`` and an empty body all
    return None, so the caller cannot tell them apart.
    """
    try:
        if not url or script_url_error(url):
            raise _ScriptNotLoaded("refused")
        response = safe_fetch(
            url,
            method="GET",
            timeout=SCRIPT_FETCH_TIMEOUT_SECONDS,
            total_timeout=SCRIPT_FETCH_TIMEOUT_SECONDS,
            max_bytes=SCRIPT_MAX_BYTES,
            allowed_schemes=SCRIPT_URL_SCHEMES,
        )
        if not 200 <= response.status_code < 300:
            raise _ScriptNotLoaded("status", response.status_code)
        # httpx decodes with the declared charset; nothing is sent here.
        # safe_fetch has already removed any Content-Encoding.
        text = httpx.Response(
            response.status_code,
            headers={"Content-Type": response.headers.get("Content-Type", "")},
            content=response.content,
        ).text
        if not text.strip():
            raise _ScriptNotLoaded("empty")
        return text
    except Exception as exc:  # noqa: BLE001 - one outcome for every failure
        # A boundary: any failure, whatever its type, must look the same to
        # the caller, and an exception escaping here would carry its text into
        # the scenario's failure message.
        logger.warning(
            "scenario_script_not_loaded",
            url=loggable_url(url),
            reason=_failure_reason(exc),
            error_type=type(exc).__name__,
            status_code=getattr(exc, "status_code", None),
        )
        return None


def script_info(script_url: str | None, script_content: str | None) -> dict[str, Any]:
    """What a saved graph records about its script: whether one was asked for
    and loaded. A script that was asked for but not loaded always records the
    same value, whatever the reason."""
    if not script_url:
        return {"has_script": False}
    if script_content:
        return {"has_script": True, "status": SCRIPT_LOADED}
    return {"has_script": False, "status": SCRIPT_UNAVAILABLE}
