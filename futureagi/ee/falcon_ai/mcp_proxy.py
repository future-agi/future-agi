import asyncio
import hashlib
import json
import time
from urllib.parse import urlparse

import httpx
import structlog
from django.utils import timezone

from agentcc.services.credential_manager import decrypt_token
from ee.falcon_ai import outbound
from ee.falcon_ai.models import CONNECTOR_CHANGED, ConnectorChanged

logger = structlog.get_logger(__name__)


class AttemptRefused(Exception):
    """A pre-send check refused an outbound attempt; its text is the answer."""


class _RecheckFailed(Exception):
    """Internal wrapper so a recheck error aborts fallbacks and retries."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__()
        self.cause: BaseException = cause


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

    @staticmethod
    def _parse_body(content_type, body):
        """Parse an MCP response body — JSON or SSE-wrapped JSON-RPC."""
        if "text/event-stream" in content_type:
            # SSE response — extract JSON-RPC from event data
            for line in body.decode("utf-8", errors="replace").splitlines():
                if line.startswith("data: "):
                    try:
                        return json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
            raise ValueError("No valid JSON-RPC found in SSE response")
        return json.loads(body)

    def _post_jsonrpc(self, url, payload, headers, timeout=None):
        """POST a JSON-RPC request and return the parsed response.

        Raises on HTTP errors or non-JSON responses. The body is read only up
        to ``outbound.MAX_RESPONSE_BYTES``; past that it raises
        ``outbound.ResponseTooLarge``, and the body of an error status is not
        read at all.
        """
        timeout = timeout or self.TIMEOUT
        with outbound.client(timeout) as client:
            with client.stream("POST", url, json=payload, headers=headers) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                body = outbound.read_body(response)
        return self._parse_body(content_type, body)

    async def _async_post_jsonrpc(self, url, payload, headers, timeout=None):
        """Async version of _post_jsonrpc, with the same bounded read."""
        timeout = timeout or self.TIMEOUT
        async with outbound.async_client(timeout) as client:
            async with client.stream(
                "POST", url, json=payload, headers=headers
            ) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                body = await outbound.aread_body(response)
        return self._parse_body(content_type, body)

    def _initialize_session(
        self, url, headers, timeout=None, before_send=None, connector=None
    ):
        """Perform MCP initialize handshake and return the Mcp-Session-Id.

        MCP streamable HTTP requires: initialize → initialized notification → ready.
        Returns session_id string or None if server doesn't use sessions.
        Only the status and headers of both replies are used; neither body
        is read. ``before_send`` runs again before the notification.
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
            with client.stream(
                "POST", url, json=init_payload, headers=headers
            ) as response:
                response.raise_for_status()
                session_id = response.headers.get("mcp-session-id")

            connector, headers = self._prepare_attempt(before_send, connector, headers)
            # Send initialized notification (no id = notification)
            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_headers = {**headers}
            if session_id:
                notif_headers["Mcp-Session-Id"] = session_id
            with client.stream("POST", url, json=notif_payload, headers=notif_headers):
                pass

        return session_id

    async def _async_initialize_session(
        self, url, headers, timeout=None, before_send=None, connector=None
    ):
        """Async version of _initialize_session; neither body is read."""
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
            async with client.stream(
                "POST", url, json=init_payload, headers=headers
            ) as response:
                response.raise_for_status()
                session_id = response.headers.get("mcp-session-id")

            connector, headers = await self._async_prepare_attempt(
                before_send, connector, headers
            )
            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_headers = {**headers}
            if session_id:
                notif_headers["Mcp-Session-Id"] = session_id
            async with client.stream(
                "POST", url, json=notif_payload, headers=notif_headers
            ):
                pass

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

    @staticmethod
    def _connector_log_id(connector) -> str | None:
        connector_id = getattr(connector, "id", None)
        return str(connector_id) if connector_id is not None else None

    @classmethod
    def evict_sessions(cls, connector_id) -> None:
        """Drop every cached session belonging to ``connector_id``."""
        if connector_id is None:
            return
        target = str(connector_id)
        for key in list(cls._session_cache):
            if key[0] == target:
                cls._session_cache.pop(key, None)

    def _clear_session(self, connector):
        """Clear cached session (e.g. on expiry)."""
        cache_key = self._session_cache_key(connector)
        if cache_key is not None:
            self._session_cache.pop(cache_key, None)

    def _apply_refreshed_connector(self, connector, headers, refreshed):
        if refreshed is None:
            return connector, headers
        if connector is None:
            return refreshed, self._build_headers(refreshed)
        old_fp = self._credential_fingerprint(connector)
        if self._credential_fingerprint(refreshed) != old_fp:
            headers = self._build_headers(refreshed)
        return refreshed, headers

    def _prepare_attempt(self, before_send, connector, headers):
        if not before_send:
            return connector, headers
        try:
            refreshed = before_send()
        except (AttemptRefused, ConnectorChanged):
            raise
        except Exception as exc:  # noqa: BLE001 - abort retries on check error
            raise _RecheckFailed(exc) from exc
        return self._apply_refreshed_connector(connector, headers, refreshed)

    async def _async_prepare_attempt(self, before_send, connector, headers):
        if not before_send:
            return connector, headers
        try:
            refreshed = await before_send()
        except (AttemptRefused, ConnectorChanged):
            raise
        except Exception as exc:  # noqa: BLE001 - abort retries on check error
            raise _RecheckFailed(exc) from exc
        return self._apply_refreshed_connector(connector, headers, refreshed)

    def _post_with_fallback(
        self, connector, payload, headers, timeout=None, before_send=None
    ):
        """Try posting to each candidate URL, returning first success.

        Uses cached sessions when available to skip re-initialization.
        Returns (url, data) tuple on success, raises last exception on failure.
        ``before_send`` runs before every outbound request and may raise
        ``AttemptRefused`` or return a refreshed connector whose credentials
        replace ``headers``.
        """
        try:
            return self._post_with_fallback_attempt(
                connector, payload, headers, timeout=timeout, before_send=before_send
            )
        except _RecheckFailed as exc:
            raise exc.cause from None

    def _post_with_fallback_attempt(
        self, connector, payload, headers, timeout=None, before_send=None
    ):
        # Try cached session first
        cached_sid, cached_url = self._get_cached_session(connector)
        if cached_sid and cached_url:
            connector, headers = self._prepare_attempt(before_send, connector, headers)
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
            connector, headers = self._prepare_attempt(before_send, connector, headers)
            if (
                self._holds_credentials(connector)
                and url.rstrip("/") != connector.server_url.rstrip("/")
            ):
                continue
            try:
                data = self._post_jsonrpc(url, payload, headers, timeout)
                logger.debug(
                    "mcp_endpoint_success",
                    connector_id=self._connector_log_id(connector),
                )
                return url, data
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 405):
                    try:
                        connector, headers = self._prepare_attempt(
                            before_send, connector, headers
                        )
                        session_id = self._initialize_session(
                            url,
                            headers,
                            timeout,
                            before_send,
                            connector=connector,
                        )
                        connector, headers = self._prepare_attempt(
                            before_send, connector, headers
                        )
                        sess_headers = {**headers}
                        if session_id:
                            sess_headers["Mcp-Session-Id"] = session_id
                        data = self._post_jsonrpc(url, payload, sess_headers, timeout)
                        logger.debug(
                            "mcp_endpoint_success",
                            connector_id=self._connector_log_id(connector),
                        )
                        # Cache this session for future calls
                        self._cache_session(connector, session_id, url)
                        return url, data
                    except (AttemptRefused, ConnectorChanged, _RecheckFailed):
                        raise
                    except Exception as init_err:
                        logger.debug(
                            "mcp_init_then_request_failed",
                            connector_id=self._connector_log_id(connector),
                            error_type=type(init_err).__name__,
                        )
                        last_error = init_err
                else:
                    logger.debug(
                        "mcp_endpoint_attempt_failed",
                        connector_id=self._connector_log_id(connector),
                        error_type=type(e).__name__,
                    )
                    last_error = e
            except (AttemptRefused, ConnectorChanged, _RecheckFailed):
                raise
            except Exception as e:
                logger.debug(
                    "mcp_endpoint_attempt_failed",
                    connector_id=self._connector_log_id(connector),
                    error_type=type(e).__name__,
                )
                last_error = e
        raise last_error

    async def _async_post_with_fallback(
        self, connector, payload, headers, timeout=None, before_send=None
    ):
        """Async version of _post_with_fallback with session caching.

        ``before_send`` is awaited before every outbound request and may return
        a refreshed connector whose credentials replace ``headers``.
        """
        try:
            return await self._async_post_with_fallback_attempt(
                connector, payload, headers, timeout=timeout, before_send=before_send
            )
        except _RecheckFailed as exc:
            raise exc.cause from None

    async def _async_post_with_fallback_attempt(
        self, connector, payload, headers, timeout=None, before_send=None
    ):
        # Try cached session first
        cached_sid, cached_url = self._get_cached_session(connector)
        if cached_sid and cached_url:
            connector, headers = await self._async_prepare_attempt(
                before_send, connector, headers
            )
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
            connector, headers = await self._async_prepare_attempt(
                before_send, connector, headers
            )
            if (
                self._holds_credentials(connector)
                and url.rstrip("/") != connector.server_url.rstrip("/")
            ):
                continue
            try:
                data = await self._async_post_jsonrpc(url, payload, headers, timeout)
                logger.debug(
                    "mcp_endpoint_success",
                    connector_id=self._connector_log_id(connector),
                )
                return url, data
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 405):
                    try:
                        connector, headers = await self._async_prepare_attempt(
                            before_send, connector, headers
                        )
                        session_id = await self._async_initialize_session(
                            url,
                            headers,
                            timeout,
                            before_send,
                            connector=connector,
                        )
                        connector, headers = await self._async_prepare_attempt(
                            before_send, connector, headers
                        )
                        sess_headers = {**headers}
                        if session_id:
                            sess_headers["Mcp-Session-Id"] = session_id
                        data = await self._async_post_jsonrpc(
                            url, payload, sess_headers, timeout
                        )
                        logger.debug(
                            "mcp_endpoint_success",
                            connector_id=self._connector_log_id(connector),
                        )
                        self._cache_session(connector, session_id, url)
                        return url, data
                    except (AttemptRefused, ConnectorChanged, _RecheckFailed):
                        raise
                    except Exception as init_err:
                        logger.debug(
                            "mcp_init_then_request_failed",
                            connector_id=self._connector_log_id(connector),
                            error_type=type(init_err).__name__,
                        )
                        last_error = init_err
                else:
                    logger.debug(
                        "mcp_endpoint_attempt_failed",
                        connector_id=self._connector_log_id(connector),
                        error_type=type(e).__name__,
                    )
                    last_error = e
            except (AttemptRefused, ConnectorChanged, _RecheckFailed):
                raise
            except Exception as e:
                logger.debug(
                    "mcp_endpoint_attempt_failed",
                    connector_id=self._connector_log_id(connector),
                    error_type=type(e).__name__,
                )
                last_error = e
        raise last_error

    async def discover_tools(self, connector):
        """Discover available tools from an external MCP server.

        Sends a JSON-RPC tools/list request and caches the result.
        Tries streamable HTTP first, falls back to SSE endpoint. If the
        connector is pointed at another server meanwhile, nothing is saved
        and the result is a failure.
        """
        loaded_target = (connector.server_url, connector.transport)
        try:
            headers = self._build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": {},
            }

            url, data = await self._async_post_with_fallback(
                connector, payload, headers
            )

            tools = data.get("result", {}).get("tools", [])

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
            logger.error(
                "mcp_discovery_error",
                connector_id=self._connector_log_id(connector),
                error_type=type(e).__name__,
            )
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
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": {},
            }

            url, data = self._post_with_fallback(connector, payload, headers)

            tools = data.get("result", {}).get("tools", [])
            if not self._save_discovery(connector, tools, loaded_target):
                return {"success": False, "error": CONNECTOR_CHANGED}
            return {"success": True, "tools": tools, "count": len(tools)}
        except ConnectorChanged:
            # A token refresh lost to another change: nothing was sent and
            # nothing is saved, the stored state included.
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as e:
            logger.error(
                "mcp_discovery_error",
                connector_id=self._connector_log_id(connector),
                error_type=type(e).__name__,
            )
            message = outbound.failure_message(e)
            self._save_error(connector, message, loaded_target)
            return {"success": False, "error": message}

    async def execute_tool(self, connector, tool_name, params, before_send=None):
        """Execute a tool on an external MCP server.

        Returns a ToolResult-like dict with content and is_error.
        Tries streamable HTTP first, falls back to SSE endpoint.
        ``before_send`` is awaited before every outbound request, retries
        and fallbacks included; ``AttemptRefused`` ends the call unsent.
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
                    url, data = await self._async_post_with_fallback_attempt(
                        connector, payload, headers, before_send=before_send
                    )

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
                        connector_id=self._connector_log_id(connector),
                        tool=tool_name,
                        attempt=attempt + 1,
                        error_type=type(e).__name__,
                    )
                    await asyncio.sleep(1)
        except ConnectorChanged:
            return self._connector_changed_tool_result(connector, tool_name)
        except AttemptRefused as refused:
            return {"content": str(refused), "is_error": True}
        except _RecheckFailed as exc:
            return self._tool_call_error_result(connector, tool_name, exc.cause)
        except Exception as e:
            return self._tool_call_error_result(connector, tool_name, e)

    def execute_tool_sync(self, connector, tool_name, params, before_send=None):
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
                    url, data = self._post_with_fallback_attempt(
                        connector, payload, headers, before_send=before_send
                    )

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
                        connector_id=self._connector_log_id(connector),
                        tool=tool_name,
                        attempt=attempt + 1,
                        error_type=type(e).__name__,
                    )
                    time.sleep(1)
        except ConnectorChanged:
            return self._connector_changed_tool_result(connector, tool_name)
        except AttemptRefused as refused:
            return {"content": str(refused), "is_error": True}
        except _RecheckFailed as exc:
            return self._tool_call_error_result(connector, tool_name, exc.cause)
        except Exception as e:
            return self._tool_call_error_result(connector, tool_name, e)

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
            return {"success": True, "status_code": 200}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as e:
            logger.info(
                "mcp_test_connection_failed",
                connector_id=self._connector_log_id(connector),
                error_type=type(e).__name__,
            )
            return {"success": False, "error": outbound.failure_message(e)}

    @classmethod
    def _tool_call_error_result(cls, connector, tool_name, exc: BaseException):
        logger.error(
            "mcp_tool_call_error",
            connector_id=cls._connector_log_id(connector),
            tool=tool_name,
            error_type=type(exc).__name__,
        )
        return {
            "content": (
                f"Error calling {connector.name}.{tool_name}: "
                f"{outbound.failure_message(exc)}"
            ),
            "is_error": True,
        }

    @classmethod
    def _connector_changed_tool_result(cls, connector, tool_name):
        """The answer to a tool call whose token refresh lost to another
        change: nothing was sent to the server."""
        logger.warning(
            "mcp_tool_call_connector_changed",
            connector_id=cls._connector_log_id(connector),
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
            "Accept-Encoding": "identity",
        }
        if connector.auth_type == "api_key":
            if outbound.header_name_allowed(connector.auth_header_name):
                headers[connector.auth_header_name] = decrypt_token(
                    connector.auth_header_value
                )
            else:
                logger.warning(
                    "mcp_connector_header_refused",
                    connector_id=self._connector_log_id(connector),
                )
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
                    connector_id=self._connector_log_id(connector),
                    error_type=type(e).__name__,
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
