"""Shared proxy for calling the docs-agent MCP server.

Uses a session pool to amortize the MCP initialize handshake across calls.
Each session is a lightweight string ID — the pool just avoids re-initializing
on every single tool call while staying safe for concurrent use.
"""

import json
import os
from collections import deque

import httpx
import structlog

logger = structlog.get_logger(__name__)

DOCS_AGENT_URL = os.environ.get("DOCS_AGENT_URL", "http://docs-agent:3002/mcp")
DOCS_AGENT_API_KEY = os.environ.get("DOCS_AGENT_API_KEY", "")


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


def call_docs_agent(tool_name: str, arguments: dict) -> str | None:
    """Call a tool on the docs-agent MCP server.

    Acquires a session from the pool (or creates one), makes the call,
    and returns the session to the pool for reuse.
    """
    session_id = _pool.acquire()

    try:
        with httpx.Client(timeout=30.0) as client:
            # Initialize if no pooled session available
            if not session_id:
                session_id = _initialize(client)

            resp = client.post(
                DOCS_AGENT_URL,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
                headers=_headers(session_id),
            )

            # Session expired — discard, create fresh, retry
            if resp.status_code == 400:
                _pool.discard(session_id)
                session_id = _initialize(client)

                resp = client.post(
                    DOCS_AGENT_URL,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                    headers=_headers(session_id),
                )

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
    except httpx.ConnectError:
        logger.warning("docs_agent_unavailable", url=DOCS_AGENT_URL)
        return None
    except Exception as e:
        logger.error("docs_agent_call_failed", error=str(e))
        # Don't return broken session to pool
        _pool.discard(session_id)
        return None
