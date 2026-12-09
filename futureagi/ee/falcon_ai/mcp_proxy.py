import asyncio
import hashlib
import json
import time
from urllib.parse import urljoin, urlparse

import httpx
import structlog
from django.utils import timezone

from agentcc.services.credential_manager import decrypt_token
from ee.falcon_ai import outbound
from ee.falcon_ai.models import CONNECTOR_CHANGED, ConnectorChanged

logger = structlog.get_logger(__name__)


class MCPConnectorProxy:
    """Proxy for calling tools on external MCP servers.

    Sessions are cached per connector (id, URL and a hash of its credential)
    to avoid reinitializing on every call. Connectors that share a URL each
    keep their own session, and a changed credential opens a new session.
    """

    TIMEOUT = 30.0  # seconds per call
    _request_id = 0
    # Cache: (connector_id, connector_url, credential_hash)
    #     -> (session_id, endpoint_url)
    #
    # Session cache is process-level (not shared across workers).
    # In multi-worker deployments (e.g., gunicorn with multiple workers),
    # each worker maintains its own cache. This is intentional -- sessions
    # are lightweight and duplicate init is harmless.
    _session_cache: dict = {}

    def _next_id(self):
        MCPConnectorProxy._request_id += 1
        return MCPConnectorProxy._request_id

    def _get_endpoint_urls(self, connector):
        """Return a list of URLs to try for JSON-RPC requests.

        For streamable HTTP: try the URL as-is, then with /mcp suffix.
        For SSE: try replacing /sse with /mcp (streamable HTTP), then the
        URL as-is (some SSE servers accept JSON-RPC POSTs at the same URL).

        This handles servers that expose /mcp for streamable HTTP
        but may be configured with /sse in the connector URL.

        A connector holding any credential is called at its configured URL
        only: credentials are bound to that exact URL and are never sent to
        another path. The other paths are tried only without credentials.
        (The legacy SSE exchange, ``_legacy_sse_exchange``, also posts to the
        message endpoint the configured URL's stream advertises, and only on
        the same origin.)
        """
        if self._holds_credentials(connector):
            return [connector.server_url]

        url = connector.server_url.rstrip("/")
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        path = parsed.path.rstrip("/")

        urls = []

        if connector.transport == "sse":
            # SSE servers: try streamable HTTP at /mcp first, then original URL
            if path.endswith("/sse"):
                mcp_path = path[:-4] + "/mcp"
                urls.append(base + mcp_path)
            elif not path.endswith("/mcp"):
                urls.append(base + path + "/mcp")
            urls.append(url)
        else:
            # Streamable HTTP: try URL as-is, then append /mcp if not already
            urls.append(url)
            if not path.endswith("/mcp"):
                urls.append(base + path + "/mcp")

        # Deduplicate while preserving order
        seen = set()
        unique = []
        for u in urls:
            if u not in seen:
                seen.add(u)
                unique.append(u)
        return unique

    def _parse_response(self, response, request_id=None):
        """Parse an MCP response — handles both JSON and SSE-wrapped JSON-RPC.

        In an event stream, the answer is the response (``result`` or
        ``error``) carrying ``request_id``, or an ``error`` with a null id;
        notifications, server requests and other ids are skipped. A stream
        that ends without it raises ``ValueError``. ``request_id=None``
        takes the first response.
        """
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            lines = [*response.text.splitlines(), ""]  # flush the last event
            for _name, data in self._sse_events(lines, float("inf")):
                try:
                    message = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict) or not (
                    "result" in message or "error" in message
                ):
                    continue
                if (
                    request_id is None
                    or message.get("id") == request_id
                    or ("error" in message and message.get("id") is None)
                ):
                    return message
            raise ValueError("No matching JSON-RPC response in SSE response")
        return response.json()

    def _post_jsonrpc(self, url, payload, headers, timeout=None):
        """POST a JSON-RPC request and return the parsed response.

        Raises on HTTP errors or non-JSON responses.
        """
        timeout = timeout or self.TIMEOUT
        with outbound.client(timeout) as client:
            response = client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return self._parse_response(response, payload.get("id"))

    async def _async_post_jsonrpc(self, url, payload, headers, timeout=None):
        """Async version of _post_jsonrpc."""
        timeout = timeout or self.TIMEOUT
        async with outbound.async_client(timeout) as client:
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return self._parse_response(response, payload.get("id"))

    def _initialize_session(self, url, headers, timeout=None):
        """Perform MCP initialize handshake and return the Mcp-Session-Id.

        MCP streamable HTTP requires: initialize → initialized notification → ready.
        Returns session_id string or None if server doesn't use sessions.
        """
        timeout = timeout or self.TIMEOUT
        init_payload = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "FutureAGI-FalconAI", "version": "1.0.0"},
            },
        }
        with outbound.client(timeout) as client:
            response = client.post(url, json=init_payload, headers=headers)
            response.raise_for_status()
            session_id = response.headers.get("mcp-session-id")

            # Send initialized notification (no id = notification)
            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_headers = {**headers}
            if session_id:
                notif_headers["Mcp-Session-Id"] = session_id
            client.post(url, json=notif_payload, headers=notif_headers)

        return session_id

    async def _async_initialize_session(self, url, headers, timeout=None):
        """Async version of _initialize_session."""
        timeout = timeout or self.TIMEOUT
        init_payload = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "FutureAGI-FalconAI", "version": "1.0.0"},
            },
        }
        async with outbound.async_client(timeout) as client:
            response = await client.post(url, json=init_payload, headers=headers)
            response.raise_for_status()
            session_id = response.headers.get("mcp-session-id")

            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_headers = {**headers}
            if session_id:
                notif_headers["Mcp-Session-Id"] = session_id
            await client.post(url, json=notif_payload, headers=notif_headers)

            return session_id

    @staticmethod
    def _holds_credentials(connector) -> bool:
        """Whether the connector stores any credential: a header value or an
        OAuth access or refresh token."""
        return any(
            getattr(connector, field, "")
            for field in (
                "auth_header_value",
                "oauth_access_token",
                "oauth_refresh_token",
            )
        )

    @staticmethod
    def _credential_fingerprint(connector):
        """SHA-256 over the connector's auth settings as stored.

        Changes whenever the auth type, header name, header value or OAuth
        access token changes, so a session opened with one credential is not
        reused with another. Only the digest is kept; the stored values are
        hashed as-is and never decrypted here.
        """
        parts = [
            getattr(connector, field, "") or ""
            for field in (
                "auth_type",
                "auth_header_name",
                "auth_header_value",
                "oauth_access_token",
            )
        ]
        material = "\x00".join(str(part) for part in parts)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _session_cache_key(connector):
        """Cache key for a connector's session: the connector itself, not
        only its URL, so two connectors pointing at the same server never
        share a remote session, plus a hash of its current credential.
        ``None`` when the connector has no id."""
        connector_id = getattr(connector, "id", None)
        if connector_id is None:
            return None
        return (
            str(connector_id),
            connector.server_url,
            MCPConnectorProxy._credential_fingerprint(connector),
        )

    def _get_cached_session(self, connector):
        """Get cached session for a connector, if any."""
        cache_key = self._session_cache_key(connector)
        if cache_key is None:
            return None, None
        cached = self._session_cache.get(cache_key)
        if cached:
            return cached  # (session_id, endpoint_url)
        return None, None

    def _cache_session(self, connector, session_id, url):
        """Cache a successful session for reuse."""
        cache_key = self._session_cache_key(connector)
        if session_id and cache_key is not None:
            # Drop entries kept for this connector under an older credential.
            for key in list(self._session_cache):
                if key[0] == cache_key[0] and key != cache_key:
                    self._session_cache.pop(key, None)
            self._session_cache[cache_key] = (session_id, url)

    def _clear_session(self, connector):
        """Clear cached session (e.g. on expiry)."""
        cache_key = self._session_cache_key(connector)
        if cache_key is not None:
            self._session_cache.pop(cache_key, None)

    def _post_with_fallback(self, connector, payload, headers, timeout=None):
        """Try posting to each candidate URL, returning first success.

        Uses cached sessions when available to skip re-initialization.
        Returns (url, data) tuple on success, raises last exception on failure.
        """
        # Try cached session first
        cached_sid, cached_url = self._get_cached_session(connector)
        if cached_sid and cached_url:
            try:
                sess_headers = {**headers, "Mcp-Session-Id": cached_sid}
                data = self._post_jsonrpc(cached_url, payload, sess_headers, timeout)
                return cached_url, data
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 401, 403, 404):
                    # Session expired or unknown to the server — clear and
                    # fall through to a single fresh init
                    self._clear_session(connector)
                else:
                    raise

        # No cache or cache miss — try URLs with initialization
        urls = self._get_endpoint_urls(connector)
        last_error = None
        for url in urls:
            try:
                data = self._post_jsonrpc(url, payload, headers, timeout)
                logger.debug("mcp_endpoint_success", url=url, connector=connector.name)
                return url, data
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 405):
                    try:
                        session_id = self._initialize_session(url, headers, timeout)
                        sess_headers = {**headers}
                        if session_id:
                            sess_headers["Mcp-Session-Id"] = session_id
                        data = self._post_jsonrpc(url, payload, sess_headers, timeout)
                        logger.debug(
                            "mcp_endpoint_success", url=url, connector=connector.name
                        )
                        # Cache this session for future calls
                        self._cache_session(connector, session_id, url)
                        return url, data
                    except Exception as init_err:
                        logger.debug(
                            "mcp_init_then_request_failed", url=url, error=str(init_err)
                        )
                        last_error = init_err
                else:
                    logger.debug("mcp_endpoint_attempt_failed", url=url, error=str(e))
                    last_error = e
            except Exception as e:
                logger.debug("mcp_endpoint_attempt_failed", url=url, error=str(e))
                last_error = e
        if self._legacy_sse_applies(connector, last_error):
            data = self._legacy_sse_exchange(connector, payload, headers, timeout)
            return connector.server_url, data
        raise last_error

    @staticmethod
    def _legacy_sse_applies(connector, error):
        """An SSE connector whose configured URL refused POST (HTTP 405), the
        way a legacy-only HTTP+SSE server does."""
        return (
            connector.transport == "sse"
            and isinstance(error, httpx.HTTPStatusError)
            and error.response.status_code == 405
        )

    @staticmethod
    def _sse_events(lines, deadline):
        """Yield ``(event, data)`` from event-stream lines, until ``deadline``
        (a ``time.monotonic()`` value; keepalives cannot extend it)."""
        name, data = "message", []
        for line in lines:
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("event stream deadline passed")
            if not line:
                if data:
                    yield name, "\n".join(data)
                name, data = "message", []
            elif line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))

    def _legacy_sse_exchange(self, connector, payload, headers, timeout=None):
        """Send ``payload`` over the legacy HTTP+SSE transport and return the
        reply: open the GET event stream at the configured URL, post the
        initialize handshake and ``payload`` to the message endpoint the
        stream advertises (same origin only), and read each reply, matched by
        request id, from the stream."""
        timeout = timeout or self.TIMEOUT
        deadline = time.monotonic() + timeout
        url = connector.server_url
        stream_headers = {**headers, "Accept": "text/event-stream"}
        stream_headers.pop("Content-Type", None)
        with outbound.client(timeout) as client:
            with client.stream("GET", url, headers=stream_headers) as stream:
                stream.raise_for_status()
                events = self._sse_events(stream.iter_lines(), deadline)
                endpoint = next((d for n, d in events if n == "endpoint"), None)
                if not endpoint:
                    raise ValueError("No message endpoint in the event stream")
                endpoint = urljoin(url, endpoint.strip())
                if urlparse(endpoint)[:2] != urlparse(url)[:2]:
                    raise ValueError("Message endpoint is on another origin")

                def send(message):
                    response = client.post(endpoint, json=message, headers=headers)
                    response.raise_for_status()

                def reply(request_id):
                    for name, data in events:
                        if name != "message":
                            continue
                        try:
                            message = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if (
                            isinstance(message, dict)
                            and message.get("id") == request_id
                            and ("result" in message or "error" in message)
                        ):
                            return message
                    raise ValueError("Event stream ended without a reply")

                initialize = {"jsonrpc": "2.0", "id": 0, "method": "initialize"}
                initialize["params"] = {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "FutureAGI-FalconAI", "version": "1.0.0"},
                }
                send(initialize)
                self._raise_on_rpc_error(reply(0))
                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send(payload)
                return reply(payload["id"])

    async def _async_post_with_fallback(
        self, connector, payload, headers, timeout=None
    ):
        """Async version of _post_with_fallback with session caching."""
        # Try cached session first
        cached_sid, cached_url = self._get_cached_session(connector)
        if cached_sid and cached_url:
            try:
                sess_headers = {**headers, "Mcp-Session-Id": cached_sid}
                data = await self._async_post_jsonrpc(
                    cached_url, payload, sess_headers, timeout
                )
                return cached_url, data
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 401, 403, 404):
                    self._clear_session(connector)
                else:
                    raise

        urls = self._get_endpoint_urls(connector)
        last_error = None
        for url in urls:
            try:
                data = await self._async_post_jsonrpc(url, payload, headers, timeout)
                logger.debug("mcp_endpoint_success", url=url, connector=connector.name)
                return url, data
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 405):
                    try:
                        session_id = await self._async_initialize_session(
                            url, headers, timeout
                        )
                        sess_headers = {**headers}
                        if session_id:
                            sess_headers["Mcp-Session-Id"] = session_id
                        data = await self._async_post_jsonrpc(
                            url, payload, sess_headers, timeout
                        )
                        logger.debug(
                            "mcp_endpoint_success", url=url, connector=connector.name
                        )
                        self._cache_session(connector, session_id, url)
                        return url, data
                    except Exception as init_err:
                        logger.debug(
                            "mcp_init_then_request_failed", url=url, error=str(init_err)
                        )
                        last_error = init_err
                else:
                    logger.debug("mcp_endpoint_attempt_failed", url=url, error=str(e))
                    last_error = e
            except Exception as e:
                logger.debug("mcp_endpoint_attempt_failed", url=url, error=str(e))
                last_error = e
        if self._legacy_sse_applies(connector, last_error):
            # The legacy exchange is blocking; run it off the event loop.
            data = await asyncio.to_thread(
                self._legacy_sse_exchange, connector, payload, headers, timeout
            )
            return connector.server_url, data
        raise last_error

    MAX_TOOL_PAGES = 100

    def _tools_list_payload(self, cursor=None):
        """A ``tools/list`` request, for the page after ``cursor`` if given."""
        params = {"cursor": cursor} if cursor else {}
        return {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/list",
            "params": params,
        }

    def _tools_page(self, data, cursors):
        """Return ``(tools, next_cursor)`` from one ``tools/list`` answer.

        ``next_cursor`` is ``None`` on the last page. Raises on a JSON-RPC
        error, and ``ValueError`` when the catalog does not end: a cursor
        seen before (recorded in ``cursors``) or more than
        ``MAX_TOOL_PAGES`` pages.
        """
        self._raise_on_rpc_error(data)
        result = data.get("result") or {}
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            cursor = None
        elif cursor in cursors or len(cursors) + 1 >= self.MAX_TOOL_PAGES:
            raise ValueError("The MCP server's tool list does not end")
        else:
            cursors.add(cursor)
        return result.get("tools") or [], cursor

    def _list_tools_sync(self, connector, headers):
        """Every page of the server's tool catalog, following ``nextCursor``."""
        tools, cursor, cursors = [], None, set()
        while True:
            payload = self._tools_list_payload(cursor)
            _url, data = self._post_with_fallback(connector, payload, headers)
            page, cursor = self._tools_page(data, cursors)
            tools.extend(page)
            if cursor is None:
                return tools

    async def _list_tools(self, connector, headers):
        """Async version of ``_list_tools_sync``."""
        tools, cursor, cursors = [], None, set()
        while True:
            payload = self._tools_list_payload(cursor)
            _url, data = await self._async_post_with_fallback(
                connector, payload, headers
            )
            page, cursor = self._tools_page(data, cursors)
            tools.extend(page)
            if cursor is None:
                return tools

    async def discover_tools(self, connector):
        """Discover available tools from an external MCP server.

        Sends JSON-RPC tools/list requests, following ``nextCursor`` until
        the catalog ends, and saves the tools only once every page arrived.
        Tries streamable HTTP first, falls back to SSE endpoint. If the
        connector is pointed at another server meanwhile, nothing is saved
        and the result is a failure.
        """
        loaded_target = (connector.server_url, connector.transport)
        try:
            headers = self._build_headers(connector)
            tools = await self._list_tools(connector, headers)

            # Update connector with discovered tools
            from channels.db import database_sync_to_async

            saved = await database_sync_to_async(self._save_discovery)(
                connector, tools, loaded_target
            )
            if not saved:
                return {"success": False, "error": CONNECTOR_CHANGED}

            return {"success": True, "tools": tools, "count": len(tools)}
        except ConnectorChanged:
            # A token refresh lost to another change: nothing was sent and
            # nothing is saved, the stored state included.
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as e:
            logger.error("mcp_discovery_error", connector=connector.name, error=str(e))
            from channels.db import database_sync_to_async

            message = outbound.failure_message(e)
            await database_sync_to_async(self._save_error)(
                connector, message, loaded_target
            )
            return {"success": False, "error": message}

    def discover_tools_sync(self, connector):
        """Synchronous version for REST API views."""
        loaded_target = (connector.server_url, connector.transport)
        try:
            headers = self._build_headers(connector)
            tools = self._list_tools_sync(connector, headers)
            if not self._save_discovery(connector, tools, loaded_target):
                return {"success": False, "error": CONNECTOR_CHANGED}
            return {"success": True, "tools": tools, "count": len(tools)}
        except ConnectorChanged:
            # A token refresh lost to another change: nothing was sent and
            # nothing is saved, the stored state included.
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as e:
            logger.error("mcp_discovery_error", connector=connector.name, error=str(e))
            message = outbound.failure_message(e)
            self._save_error(connector, message, loaded_target)
            return {"success": False, "error": message}

    async def execute_tool(self, connector, tool_name, params):
        """Execute a tool on an external MCP server.

        Returns a ToolResult-like dict with content and is_error.
        Tries streamable HTTP first, falls back to SSE endpoint.
        """
        try:
            headers = self._build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": params or {},
                },
            }

            for attempt in range(3):
                try:
                    url, data = await self._async_post_with_fallback(
                        connector, payload, headers
                    )
                    self._raise_on_rpc_error(data)

                    result = data.get("result", {})
                    # MCP returns content as array of {type, text} blocks
                    content_blocks = result.get("content", [])
                    text_content = "\n".join(
                        block.get("text", "")
                        for block in content_blocks
                        if block.get("type") == "text"
                    )
                    is_error = result.get("isError", False)

                    return {
                        "content": text_content or json.dumps(result),
                        "is_error": is_error,
                    }
                except (httpx.TimeoutException, httpx.HTTPStatusError) as e:
                    if attempt == 2 or (
                        isinstance(e, httpx.HTTPStatusError)
                        and e.response.status_code < 500
                    ):
                        raise
                    logger.warning(
                        "mcp_tool_retry",
                        connector=connector.name,
                        tool=tool_name,
                        attempt=attempt + 1,
                        error=str(e),
                    )
                    await asyncio.sleep(1)
        except ConnectorChanged:
            return self._connector_changed_tool_result(connector, tool_name)
        except Exception as e:
            logger.error(
                "mcp_tool_call_error",
                connector=connector.name,
                tool=tool_name,
                error=str(e),
            )
            return {
                "content": (
                    f"Error calling {connector.name}.{tool_name}: "
                    f"{outbound.failure_message(e)}"
                ),
                "is_error": True,
            }

    def execute_tool_sync(self, connector, tool_name, params):
        """Synchronous version of execute_tool for use in threaded contexts."""
        try:
            headers = self._build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": params or {},
                },
            }

            for attempt in range(3):
                try:
                    url, data = self._post_with_fallback(connector, payload, headers)
                    self._raise_on_rpc_error(data)

                    result = data.get("result", {})
                    content_blocks = result.get("content", [])
                    text_content = "\n".join(
                        block.get("text", "")
                        for block in content_blocks
                        if block.get("type") == "text"
                    )
                    is_error = result.get("isError", False)

                    return {
                        "content": text_content or json.dumps(result),
                        "is_error": is_error,
                    }
                except (httpx.TimeoutException, httpx.HTTPStatusError) as e:
                    if attempt == 2 or (
                        isinstance(e, httpx.HTTPStatusError)
                        and e.response.status_code < 500
                    ):
                        raise
                    logger.warning(
                        "mcp_tool_retry",
                        connector=connector.name,
                        tool=tool_name,
                        attempt=attempt + 1,
                        error=str(e),
                    )
                    time.sleep(1)
        except ConnectorChanged:
            return self._connector_changed_tool_result(connector, tool_name)
        except Exception as e:
            logger.error(
                "mcp_tool_call_error",
                connector=connector.name,
                tool=tool_name,
                error=str(e),
            )
            return {
                "content": (
                    f"Error calling {connector.name}.{tool_name}: "
                    f"{outbound.failure_message(e)}"
                ),
                "is_error": True,
            }

    def test_connection_sync(self, connector):
        """Test if we can connect to the MCP server. Synchronous for REST API."""
        try:
            headers = self._build_headers(connector)
            # Try a simple tools/list call with fallback
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": {},
            }
            url, data = self._post_with_fallback(
                connector, payload, headers, timeout=10.0
            )
            self._raise_on_rpc_error(data)
            return {"success": True, "status_code": 200}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as e:
            logger.info(
                "mcp_test_connection_failed", connector=connector.name, error=str(e)
            )
            return {"success": False, "error": outbound.failure_message(e)}

    @staticmethod
    def _raise_on_rpc_error(data):
        """Raise ``outbound.RPCError`` when a JSON-RPC answer carries a
        top-level ``error``, whatever the HTTP status was."""
        if isinstance(data, dict) and data.get("error") is not None:
            error = data["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise outbound.RPCError(code)

    @staticmethod
    def _connector_changed_tool_result(connector, tool_name):
        """The answer to a tool call whose token refresh lost to another
        change: nothing was sent to the server."""
        logger.warning(
            "mcp_tool_call_connector_changed",
            connector=connector.name,
            tool=tool_name,
        )
        return {
            "content": (
                f"Error calling {connector.name}.{tool_name}: {CONNECTOR_CHANGED}"
            ),
            "is_error": True,
        }

    def _build_headers(self, connector):
        """Build auth headers for the MCP server.

        Raises ``ConnectorChanged`` if refreshing the OAuth token lost to
        another change; callers answer with ``CONNECTOR_CHANGED`` and save
        nothing.
        """
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if connector.auth_type == "api_key":
            if outbound.header_name_allowed(connector.auth_header_name):
                headers[connector.auth_header_name] = decrypt_token(
                    connector.auth_header_value
                )
            else:
                logger.warning("mcp_connector_header_refused", connector=connector.name)
        elif connector.auth_type == "bearer":
            headers["Authorization"] = (
                f"Bearer {decrypt_token(connector.auth_header_value)}"
            )
        elif connector.auth_type == "oauth":
            from ee.falcon_ai.oauth_client import get_valid_access_token

            try:
                access_token = get_valid_access_token(connector)
                headers["Authorization"] = f"Bearer {access_token}"
            except ConnectorChanged:
                # The refresh lost to another change: no request is sent at
                # all, rather than one without the header.
                raise
            except RuntimeError as e:
                logger.error(
                    "oauth_header_error",
                    connector=connector.name,
                    error=str(e),
                )
        return headers

    def _save_discovery(self, connector, tools, loaded_target):
        """Save discovered tools to the connector model.

        Saves only while the connector still points at ``loaded_target``, the
        server the tools came from; returns whether it saved.
        """
        connector.discovered_tools = tools
        connector.enabled_tool_names = [t.get("name", "") for t in tools]
        connector.is_verified = True
        connector.last_discovery_at = timezone.now()
        connector.last_error = ""
        return connector.save_if_target_unchanged(
            loaded_target,
            [
                "discovered_tools",
                "enabled_tool_names",
                "is_verified",
                "last_discovery_at",
                "last_error",
            ],
        )

    def _save_error(self, connector, error, loaded_target):
        """Save error to the connector model, while it still points at
        ``loaded_target``; returns whether it saved."""
        connector.last_error = error[:500]
        connector.is_verified = False
        return connector.save_if_target_unchanged(
            loaded_target, ["last_error", "is_verified"]
        )
