"""Shared proxy for calling the docs-agent MCP server.

Uses a session pool to amortize the MCP initialize handshake across calls.
Each session is a lightweight string ID — the pool just avoids re-initializing
on every single tool call while staying safe for concurrent use.

A self-hosted install has no such server. "Nobody is there" is therefore told
apart from "somebody is there and something is wrong": only the first one lets
the tools use the public list of pages instead.
"""

import json
import os
import socket
import time
from collections import deque
from typing import Any

import httpcore
import httpx
import structlog
from django.conf import settings

from tfc.ee_loader import is_cloud_env
from tfc.utils.ssrf_guard import run_before_deadline
from tfc.utils.ssrf_httpx import _install_backend

logger = structlog.get_logger(__name__)

# Compose files pass an empty value when the variable is not set.
DOCS_AGENT_URL = os.environ.get("DOCS_AGENT_URL") or "http://docs-agent:3002/mcp"
DOCS_AGENT_API_KEY = os.environ.get("DOCS_AGENT_API_KEY", "")

# One budget for everything a call does. Falcon gives up on a tool after 30
# seconds, and nothing may work on for an answer that nobody reads.
CALL_SECONDS = 25
# To look up the name and connect. The server is on the same network.
CONNECT_SECONDS = 2
# So long an unreachable server is left alone, in each process.
RETRY_SECONDS = 3 * 60


class MCPSessionPool:
    """Pool of MCP session IDs. Thread/async safe via deque (atomic append/pop)."""

    def __init__(self, max_size=5):
        self._pool = deque(maxlen=max_size)

    def acquire(self):
        """Get a session ID from the pool, or None if empty."""
        try:
            return self._pool.pop()
        except IndexError:
            return None

    def release(self, session_id):
        """Return a session ID to the pool."""
        if session_id:
            self._pool.append(session_id)

    def discard(self, session_id):
        """Drop a session (e.g. expired). Don't return to pool."""
        pass  # nothing to do — it's just not returned


_pool = MCPSessionPool()
_next_try = 0.0


class _DeadlineStream(httpcore.NetworkStream):
    """A connection whose every read and write ends at the deadline of the call.

    The timeouts of an HTTP client hold for one read. A server that sends a few
    bytes now and then would never run into them.
    """

    def __init__(self, stream: httpcore.NetworkStream, deadline: float) -> None:
        self._stream = stream
        self._deadline = deadline

    def _left(self, error: type[Exception]) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise error("The time for this call is over.")
        return left

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, self._left(httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, self._left(httpcore.WriteTimeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: Any,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        left = self._left(httpcore.ConnectTimeout)
        stream = self._stream.start_tls(ssl_context, server_hostname, left)
        return _DeadlineStream(stream, self._deadline)

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _DeadlineBackend(httpcore.NetworkBackend):
    """Connects within CONNECT_SECONDS and knows whether anybody answered."""

    def __init__(self, deadline: float) -> None:
        self._deadline = deadline
        self._inner = httpcore.SyncBackend()
        self.connected = False

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        deadline = min(self._deadline, time.monotonic() + CONNECT_SECONDS)
        error: Exception = httpcore.ConnectTimeout("No connection in time.")
        try:
            # The lookup has no timeout of its own, so only the wait for it ends.
            found = run_before_deadline(
                socket.getaddrinfo, (host, port, 0, socket.SOCK_STREAM), deadline
            )
        except (OSError, UnicodeError) as e:  # TimeoutError is an OSError
            raise httpcore.ConnectError(f"{host} was not found: {e}") from e
        for *_, address in found:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                stream = self._inner.connect_tcp(
                    address[0], port, left, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
                continue
            self.connected = True
            return _DeadlineStream(stream, self._deadline)
        raise error


def _open_client(backend: _DeadlineBackend) -> httpx.Client:
    transport = httpx.HTTPTransport()
    _install_backend(transport, backend)
    return httpx.Client(transport=transport, timeout=CALL_SECONDS)


def _headers(session_id=None):
    h = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if DOCS_AGENT_API_KEY:
        h["X-API-Key"] = DOCS_AGENT_API_KEY
    if session_id:
        h["mcp-session-id"] = session_id
    return h


def _initialize(client):
    """Create a new MCP session. Returns session ID."""
    resp = client.post(
        DOCS_AGENT_URL,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "falcon-ai", "version": "1.0.0"},
            },
        },
        headers=_headers(),
    )
    resp.raise_for_status()
    sid = resp.headers.get("mcp-session-id", "")

    # Send initialized notification
    client.post(
        DOCS_AGENT_URL,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=_headers(sid),
    )
    return sid


class DocsAgentToolError(Exception):
    """The docs agent replied, but reported the tool call as failed."""


class DocsAgentFault(Exception):
    """The docs agent is there, but the call to it failed. Fit to be shown."""


def _text_of(result):
    return "\n".join(
        b["text"]
        for b in result.get("content", [])
        if isinstance(b, dict) and b.get("type") == "text"
    )


def _checked_result(data):
    """Return the MCP ``result``; raise for JSON-RPC errors and tool errors."""
    if not isinstance(data, dict):
        raise DocsAgentToolError("Documentation service sent an unexpected reply.")
    error = data.get("error")
    if error is not None or not isinstance(data.get("result"), dict):
        message = error.get("message") if isinstance(error, dict) else None
        raise DocsAgentToolError(message or "Documentation service returned an error.")
    result = data["result"]
    if result.get("isError"):
        raise DocsAgentToolError(
            _text_of(result) or "Documentation tool reported an error."
        )
    return result


def _parse_response(resp):
    """Extract text content from an MCP response (JSON or SSE).

    Raises DocsAgentToolError when the reply is a JSON-RPC error or an MCP
    tool result with ``isError`` set.
    """
    content_type = resp.headers.get("content-type", "")

    if "text/event-stream" in content_type:
        for line in resp.text.split("\n"):
            if line.startswith("data: "):
                data = json.loads(line[6:])
                if not isinstance(data, dict) or not (
                    "result" in data or "error" in data
                ):
                    continue  # notification, not the reply to our call
                text = _text_of(_checked_result(data))
                if text:
                    return text
        return None

    result = _checked_result(resp.json())
    return _text_of(result) or json.dumps(result)


def _fault(error: Exception) -> DocsAgentFault:
    if isinstance(error, httpx.HTTPStatusError):
        what = f"answered with HTTP {error.response.status_code}"
    elif isinstance(error, httpx.TimeoutException):
        what = "did not answer in time"
    elif isinstance(error, httpx.TransportError):
        what = "broke off the connection"
    else:
        what = "sent a reply that could not be read"
    return DocsAgentFault(f"the documentation service {what}")


def _nobody_there(error: Exception) -> None:
    """Leave the server alone for a while, and say so once and not every time."""
    global _next_try
    _next_try = time.monotonic() + RETRY_SECONDS
    # Future AGI Cloud has this server, so there it is a fault.
    cloud = is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", None))
    log = logger.error if cloud else logger.warning
    log("docs_agent_unavailable", url=DOCS_AGENT_URL, error=str(error))


def call_docs_agent(tool_name: str, arguments: dict) -> str | None:
    """Call a tool on the docs-agent MCP server.

    Acquires a session from the pool (or creates one), makes the call,
    and returns the session to the pool for reuse.

    Returns None only when no server can be reached at the address. Everything
    else that goes wrong is raised: DocsAgentToolError when the tool failed, and
    DocsAgentFault when the server did.
    """
    if time.monotonic() < _next_try:
        return None
    backend = _DeadlineBackend(time.monotonic() + CALL_SECONDS)
    session_id = _pool.acquire()
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }

    try:
        with _open_client(backend) as client:
            # Initialize if no pooled session available
            if not session_id:
                session_id = _initialize(client)

            resp = client.post(DOCS_AGENT_URL, json=call, headers=_headers(session_id))

            # Session expired — discard, create fresh, retry
            if resp.status_code == 400:
                _pool.discard(session_id)
                session_id = _initialize(client)
                resp = client.post(
                    DOCS_AGENT_URL, json=call, headers=_headers(session_id)
                )

            resp.raise_for_status()
            result = _parse_response(resp)
            if not result:
                raise DocsAgentToolError("Documentation service sent an empty reply.")

            # Return session to pool for reuse
            _pool.release(session_id)
            return result

    except DocsAgentToolError:
        # The session is still valid; the tool itself failed. Let the caller
        # report the upstream message as an error instead of "unavailable".
        _pool.release(session_id)
        raise
    except Exception as e:
        # Don't return broken session to pool
        _pool.discard(session_id)
        never_there = isinstance(e, httpx.ConnectError | httpx.ConnectTimeout)
        if never_there and not backend.connected:
            _nobody_there(e)
            return None
        raise _fault(e) from e
