"""Shared proxy for calling the docs-agent MCP server.

Uses a session pool to amortize the MCP initialize handshake across calls.
Each session is a lightweight string ID — the pool just avoids re-initializing
on every single tool call while staying safe for concurrent use.

An install has this server only when DOCS_AGENT_URL names it. Without it the
docs tools use the public list of pages (``_public_docs``). With it they use the
server alone, and a failure of the server is told as one.
"""

import json
import os
import time
from collections import deque

import httpx
import structlog

logger = structlog.get_logger(__name__)

DOCS_AGENT_URL = os.environ.get("DOCS_AGENT_URL", "").strip()
DOCS_AGENT_API_KEY = os.environ.get("DOCS_AGENT_API_KEY", "")
# As long as Falcon waits for a tool.
CALL_SECONDS = 30.0
MAX_REPLY_BYTES = 4 * 1024 * 1024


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


def _post(client, deadline, message, session_id=None):
    """Send one message. The reply is read within the limits of the call.

    The timeout of the client holds for one read. A server that only keeps the
    connection alive would never run into it.
    """
    with client.stream(
        "POST", DOCS_AGENT_URL, json=message, headers=_headers(session_id)
    ) as resp:
        body = bytearray()
        for chunk in resp.iter_bytes():
            body += chunk
            if len(body) > MAX_REPLY_BYTES:
                raise ValueError(f"The reply is over {MAX_REPLY_BYTES} bytes.")
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("The time for this call is over.")
        kept = ("content-type", "mcp-session-id")
        return httpx.Response(
            resp.status_code,
            headers={name: resp.headers[name] for name in kept if name in resp.headers},
            content=bytes(body),
            request=resp.request,
        )


def _initialize(client, deadline):
    """Create a new MCP session. Returns session ID."""
    resp = _post(
        client,
        deadline,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "falcon-ai", "version": "1.0.0"},
            },
        },
    )
    resp.raise_for_status()
    sid = resp.headers.get("mcp-session-id", "")

    # Send initialized notification
    _post(
        client, deadline, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid
    )
    return sid


class DocsAgentToolError(Exception):
    """The docs agent replied, but reported the tool call as failed."""


class DocsAgentFault(Exception):
    """The docs agent could not be used. The message is fit to be shown."""


def _text_of(result):
    return "\n".join(
        b["text"]
        for b in result.get("content", [])
        if isinstance(b, dict) and b.get("type") == "text"
    ).strip()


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

    Raises DocsAgentToolError when the reply is a JSON-RPC error, an MCP
    tool result with ``isError`` set, or a result without any text.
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
    elif text := _text_of(_checked_result(resp.json())):
        return text
    raise DocsAgentToolError("Documentation service sent an empty reply.")


def _fault(error: Exception) -> DocsAgentFault:
    if isinstance(error, httpx.HTTPStatusError):
        what = f"answered with HTTP {error.response.status_code}"
    elif isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
        what = "could not be reached"
    elif isinstance(error, httpx.TimeoutException):
        what = "did not answer in time"
    elif isinstance(error, httpx.TransportError):
        what = "broke off the connection"
    else:
        what = "sent a reply that could not be read"
    return DocsAgentFault(f"the documentation service {what}")


def call_docs_agent(tool_name: str, arguments: dict) -> str | None:
    """Call a tool on the docs-agent MCP server.

    Acquires a session from the pool (or creates one), makes the call,
    and returns the session to the pool for reuse.

    Returns None only when this install has no docs agent. Everything that goes
    wrong is raised: DocsAgentToolError when the tool failed, DocsAgentFault when
    the server did.
    """
    if not DOCS_AGENT_URL:
        return None
    session_id = _pool.acquire()
    deadline = time.monotonic() + CALL_SECONDS
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }

    try:
        with httpx.Client(timeout=CALL_SECONDS) as client:
            # Initialize if no pooled session available
            if not session_id:
                session_id = _initialize(client, deadline)

            resp = _post(client, deadline, call, session_id)

            # Session expired or unknown after a restart: create fresh, retry
            if resp.status_code in (400, 404):
                _pool.discard(session_id)
                session_id = _initialize(client, deadline)
                resp = _post(client, deadline, call, session_id)

            resp.raise_for_status()
            result = _parse_response(resp)

            # Return session to pool for reuse
            _pool.release(session_id)
            return result

    except DocsAgentToolError:
        # The session is still valid; the tool itself failed. Let the caller
        # report the upstream message as an error instead of "unavailable".
        _pool.release(session_id)
        raise
    except Exception as e:
        logger.error("docs_agent_call_failed", url=DOCS_AGENT_URL, error=str(e))
        # Don't return broken session to pool
        _pool.discard(session_id)
        raise _fault(e) from e
