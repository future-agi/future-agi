"""Outbound requests to MCP connector servers and their OAuth endpoints.

Every request to a connector's server, and to the OAuth endpoints that server
advertises, goes through ``tfc.utils.ssrf_httpx``: public addresses only,
checked on each connection, and each redirect hop checked the same way. A
self-hosted install that runs its MCP servers on a private network can allow
private addresses with ``FALCON_MCP_ALLOW_PRIVATE_URLS``; loopback and
link-local addresses stay refused either way.

The JSON-RPC replies of a connector's server are read with ``read_body`` or
``aread_body``, which stop at ``MAX_RESPONSE_BYTES``. Those requests ask for
an unencoded reply, and a reply sent with a content encoding is refused before
any of it is read: one compressed chunk could expand past any limit before it
is counted. ``status_of`` checks a URL's status without reading any body.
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
        "accept-encoding",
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

# The most one response body from a connector's server may hold. Bodies are
# read as sent, never decoded; a longer one is refused and not read further.
MAX_RESPONSE_BYTES = 25 * 1024 * 1024

# Content-Encoding values under which a body is read as sent.
_UNENCODED = frozenset({"", "identity"})

# Redirects ``status_of`` follows before it gives up.
MAX_REDIRECTS = 5

RESPONSE_TOO_LARGE = "The MCP server's answer was too large to read."
RESPONSE_ENCODED = (
    "The MCP server sent a compressed answer; only uncompressed answers are read."
)


class ResponseTooLarge(ValueError):
    """A response body went past ``MAX_RESPONSE_BYTES``."""

    def __init__(self) -> None:
        super().__init__(RESPONSE_TOO_LARGE)


class ResponseEncoded(ValueError):
    """A response declared a content encoding other than identity."""

    def __init__(self) -> None:
        super().__init__(RESPONSE_ENCODED)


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


def status_of(url: str, *, timeout: float) -> int:
    """Probe the connector without consuming its event stream or redirect bodies."""
    with client(timeout) as http:
        request = http.build_request(
            "GET",
            url,
            headers={"Accept": "text/event-stream", "Accept-Encoding": "identity"},
        )
        for _ in range(MAX_REDIRECTS + 1):
            # Automatic redirects would read each intermediate body, even in
            # streaming mode. Send the prepared next request on the pinned client.
            response = http.send(request, stream=True, follow_redirects=False)
            try:
                if response.next_request is None:
                    return response.status_code
                request = response.next_request
            finally:
                response.close()
        raise httpx.TooManyRedirects("Too many connector redirects.", request=request)


def _check_body_headers(response: httpx.Response, limit: int) -> None:
    """Check the encoding and declared length before httpx starts decoding."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in _UNENCODED:
        raise ResponseEncoded()
    try:
        declared = int(response.headers.get("content-length", ""))
    except ValueError:
        return  # Unknown length; the iterator still enforces the limit.
    if declared > limit:
        raise ResponseTooLarge()


def read_body(response: httpx.Response) -> bytes:
    """The body of a response opened with ``client(...).stream(...)``.

    Refuses encoded replies before reading. Raises ``ResponseTooLarge`` if
    the body or its declared length exceeds ``MAX_RESPONSE_BYTES``.
    """
    limit = MAX_RESPONSE_BYTES
    _check_body_headers(response, limit)
    body = bytearray()
    for chunk in response.iter_bytes():
        if len(body) + len(chunk) > limit:
            raise ResponseTooLarge()
        body.extend(chunk)
    return bytes(body)


async def aread_body(response: httpx.Response) -> bytes:
    """``read_body`` for a response opened with ``async_client(...).stream``."""
    limit = MAX_RESPONSE_BYTES
    _check_body_headers(response, limit)
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            raise ResponseTooLarge()
        body.extend(chunk)
    return bytes(body)


def failure_message(exc: BaseException) -> str:
    """What a caller may be told about a failed request, without echoing the
    remote server's or the network's own text."""
    if isinstance(exc, SsrfBlocked):
        return URL_NOT_ALLOWED
    if isinstance(exc, httpx.HTTPStatusError):
        return f"The MCP server answered with HTTP {exc.response.status_code}."
    if isinstance(exc, httpx.TimeoutException):
        return "The MCP server did not answer in time."
    if isinstance(exc, httpx.HTTPError):
        return "Could not reach the MCP server."
    if isinstance(exc, ResponseTooLarge):
        return RESPONSE_TOO_LARGE
    if isinstance(exc, ResponseEncoded):
        return RESPONSE_ENCODED
    if isinstance(exc, ValueError):
        return "The MCP server's answer could not be read."
    return "The request to the MCP server failed."


def oauth_failure_message(exc: BaseException) -> str:
    """Like ``failure_message``; the OAuth client's own ``RuntimeError`` texts
    are written here and carry no remote content, so they are kept."""
    if type(exc) is RuntimeError:
        return str(exc)
    return failure_message(exc)
