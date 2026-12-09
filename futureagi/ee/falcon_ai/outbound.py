"""Outbound requests to MCP connector servers and their OAuth endpoints.

Every request to a connector's server, and to the OAuth endpoints that server
advertises, goes through ``tfc.utils.ssrf_httpx``: public addresses only,
checked on each connection, and each redirect hop checked the same way. A
self-hosted install that runs its MCP servers on a private network can allow
private addresses with ``FALCON_MCP_ALLOW_PRIVATE_URLS``; loopback and
link-local addresses stay refused either way.
"""

import os
import re

import httpx

from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.ssrf_httpx import check_outbound_url, pinned_async_client, pinned_client

ALLOW_PRIVATE_ENV = "FALCON_MCP_ALLOW_PRIVATE_URLS"

URL_NOT_ALLOWED = (
    "The connector URL must be an http(s) URL on a public address. Private, "
    "loopback and link-local addresses and internal host names are not allowed."
)

# A connector's custom header carries its credential. Platform-reserved names:
# the transport's own headers, proxy and routing headers, and headers that
# hosting platforms reserve for their own services.
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,100}$")
_FORBIDDEN_HEADER_NAMES = frozenset(
    {
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "upgrade",
        "te",
        "trailer",
        "expect",
        "forwarded",
        "via",
        "accept",
        "mcp-session-id",
        "metadata",
        "metadata-flavor",
        "x-google-metadata-request",
        "x-aws-ec2-metadata-token",
        "x-aws-ec2-metadata-token-ttl-seconds",
        "x-identity-header",
    }
)
_FORBIDDEN_HEADER_PREFIXES = ("proxy-", "x-forwarded-", "x-real-", "x-envoy-")

HEADER_NOT_ALLOWED = (
    "This header name cannot be used for the connector's credential; use "
    "Authorization or another API key header."
)


def private_targets_allowed() -> bool:
    return os.environ.get(ALLOW_PRIVATE_ENV, "").strip().lower() in ("1", "t", "true")


def check_connector_url(url: str) -> None:
    """Raise ``ValueError`` (``URL_NOT_ALLOWED``) unless the URL may be saved.

    A host that does not resolve from here is accepted: every connection is
    checked again when it is made.
    """
    try:
        check_outbound_url(
            url, allow_private=private_targets_allowed(), allow_unresolvable=True
        )
    except SsrfBlocked:
        raise ValueError(URL_NOT_ALLOWED) from None


def header_name_allowed(name: str) -> bool:
    if not isinstance(name, str) or not _HEADER_NAME.match(name):
        return False
    lowered = name.lower()
    return lowered not in _FORBIDDEN_HEADER_NAMES and not lowered.startswith(
        _FORBIDDEN_HEADER_PREFIXES
    )


def client(timeout: float) -> httpx.Client:
    return pinned_client(allow_private=private_targets_allowed(), timeout=timeout)


def async_client(timeout: float) -> httpx.AsyncClient:
    return pinned_async_client(allow_private=private_targets_allowed(), timeout=timeout)


def redirecting_client(timeout: float) -> httpx.Client:
    """For OAuth metadata discovery, which may redirect; each hop is checked."""
    return pinned_client(
        allow_private=private_targets_allowed(), follow_redirects=True, timeout=timeout
    )


class RPCError(Exception):
    """The MCP server answered with a JSON-RPC ``error`` instead of a result.

    Only the numeric error code is kept; the server's own text is not."""

    def __init__(self, code=None):
        self.code = code if type(code) is int else None
        super().__init__(f"JSON-RPC error {self.code}")


def failure_message(exc: BaseException) -> str:
    """What a caller may be told about a failed request, without echoing the
    remote server's or the network's own text."""
    if isinstance(exc, RPCError):
        if exc.code is None:
            return "The MCP server answered with an error."
        return f"The MCP server answered with error {exc.code}."
    if isinstance(exc, SsrfBlocked):
        return URL_NOT_ALLOWED
    if isinstance(exc, httpx.HTTPStatusError):
        return f"The MCP server answered with HTTP {exc.response.status_code}."
    if isinstance(exc, httpx.TimeoutException):
        return "The MCP server did not answer in time."
    if isinstance(exc, httpx.HTTPError):
        return "Could not reach the MCP server."
    if isinstance(exc, ValueError):
        return "The MCP server's answer could not be read."
    return "The request to the MCP server failed."


def oauth_failure_message(exc: BaseException) -> str:
    """Like ``failure_message``; the OAuth client's own ``RuntimeError`` texts
    are written here and carry no remote content, so they are kept."""
    if type(exc) is RuntimeError:
        return str(exc)
    return failure_message(exc)
