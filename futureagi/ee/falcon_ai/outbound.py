"""Outbound requests to MCP connector servers and their OAuth endpoints.

Every request to a connector's server, and to the OAuth endpoints that server
advertises, goes through ``tfc.utils.ssrf_httpx``: public addresses only,
checked on each connection, and each redirect hop checked the same way. A
self-hosted install that runs its MCP servers on a private network can allow
private addresses with ``FALCON_MCP_ALLOW_PRIVATE_URLS``; loopback and
link-local addresses stay refused either way.

The JSON-RPC replies of a connector's server, and the replies of its OAuth
metadata, registration and token endpoints (``get_json`` and ``post_json``),
are read with ``read_body`` or ``aread_body``, which stop at
``MAX_RESPONSE_BYTES``. Those requests ask for an unencoded reply, and a reply
sent with a content encoding is refused before any of it is read: one
compressed chunk could expand past any limit before it is counted.
``status_of`` checks a URL's status without reading any body. ``status_of``
and ``get_json`` follow at most ``MAX_REDIRECTS`` redirects themselves and
never read a redirect's body. A legacy event stream is read line by line with
``iter_lines``, which stops once the stream has carried ``MAX_RESPONSE_BYTES``.
"""

import codecs
import json
import os
import re

import httpx

from ee.falcon_ai import _ssrf_compat
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.ssrf_httpx import check_outbound_url, pinned_async_client, pinned_client

_DEFAULT_PINNED_CLIENT = pinned_client
_DEFAULT_PINNED_ASYNC_CLIENT = pinned_async_client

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

# The most one response body from a connector's server or its OAuth endpoints
# may hold. Bodies are read as sent, never decoded; a longer one is refused and
# not read further.
MAX_RESPONSE_BYTES = 25 * 1024 * 1024

# Content-Encoding values under which a body is read as sent.
_UNENCODED = frozenset({"", "identity"})

# Line ends in an event stream: CRLF, LF or CR.
_LINE_END = re.compile(r"\r\n|\r|\n")

# Redirects ``status_of`` and ``get_json`` follow before they give up.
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
    if pinned_client is not _DEFAULT_PINNED_CLIENT:
        return pinned_client(allow_private=private_targets_allowed(), timeout=timeout)
    return _ssrf_compat.guarded_httpx_client(timeout=timeout)


def async_client(timeout: float) -> httpx.AsyncClient:
    if pinned_async_client is not _DEFAULT_PINNED_ASYNC_CLIENT:
        return pinned_async_client(
            allow_private=private_targets_allowed(), timeout=timeout
        )
    return _ssrf_compat.guarded_async_httpx_client(timeout=timeout)


def redirecting_client(timeout: float) -> httpx.Client:
    """A client that follows redirects, each hop checked. OAuth metadata
    discovery uses ``get_json``, which follows them without reading their
    bodies."""
    if pinned_client is not _DEFAULT_PINNED_CLIENT:
        return pinned_client(
            allow_private=private_targets_allowed(),
            follow_redirects=True,
            timeout=timeout,
        )
    return _ssrf_compat.guarded_httpx_client(timeout=timeout)


def _send_following_redirects(
    http: httpx.Client, request: httpx.Request
) -> httpx.Response:
    """Send ``request`` and follow at most ``MAX_REDIRECTS`` redirects.

    Automatic redirects would read each intermediate body, even in streaming
    mode. Each redirect response is closed unread here and the next request is
    sent on the same pinned client. The final response is returned open, with
    none of its body read; the caller closes it.
    """
    follow = pinned_client is not _DEFAULT_PINNED_CLIENT
    for _ in range(MAX_REDIRECTS + 1):
        response = http.send(request, stream=True, follow_redirects=False)
        if not follow or response.next_request is None:
            return response
        request = response.next_request
        response.close()
    raise httpx.TooManyRedirects("Too many connector redirects.", request=request)


def status_of(url: str, *, timeout: float) -> int:
    """Probe the connector without consuming its event stream or redirect bodies."""
    with client(timeout) as http:
        request = http.build_request(
            "GET",
            url,
            headers={"Accept": "text/event-stream", "Accept-Encoding": "identity"},
        )
        response = _send_following_redirects(http, request)
        response.close()
        return response.status_code


def get_json(url: str, *, timeout: float):
    """The decoded JSON body of a GET to ``url``, or ``None`` if the final
    status is not 200.

    Redirects are followed as ``status_of`` follows them. Only the body of a
    200 reply is read, with ``read_body``; no other body is read.
    """
    with client(timeout) as http:
        request = http.build_request(
            "GET", url, headers={"Accept-Encoding": "identity"}
        )
        response = _send_following_redirects(http, request)
        try:
            if response.status_code != 200:
                return None
            body = read_body(response)
        finally:
            response.close()
    return json.loads(body)


def post_json(url: str, *, timeout: float, headers=None, **request):
    """The decoded JSON body of a POST to ``url``.

    ``request`` holds the body (``json=`` or ``data=``). Redirects are not
    followed. A status other than 2xx raises ``httpx.HTTPStatusError`` before
    any of the body is read; a 2xx body is read with ``read_body``.
    """
    headers = {**(headers or {}), "Accept-Encoding": "identity"}
    with client(timeout) as http:
        with http.stream("POST", url, headers=headers, **request) as response:
            response.raise_for_status()
            body = read_body(response)
    return json.loads(body)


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


def iter_lines(response: httpx.Response):
    """The lines of an event stream opened with ``client(...).stream(...)``.

    Refuses encoded replies before reading. Raises ``ResponseTooLarge`` once
    the stream has carried more than ``MAX_RESPONSE_BYTES``, counted as the
    bytes arrive, so neither a long stream nor one endless line is held.
    """
    limit = MAX_RESPONSE_BYTES
    _check_body_headers(response, limit)
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    received = 0
    pending = ""
    for chunk in response.iter_bytes():
        received += len(chunk)
        if received > limit:
            raise ResponseTooLarge()
        pending += decoder.decode(chunk)
        # A trailing CR may be the first half of a CRLF still in transit.
        held = "\r" if pending.endswith("\r") else ""
        lines = _LINE_END.split(pending[: len(pending) - len(held)])
        pending = lines.pop() + held
        yield from lines
    pending += decoder.decode(b"", final=True)
    if pending:
        yield from _LINE_END.split(pending.removesuffix("\r"))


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
