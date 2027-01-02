import asyncio
import concurrent.futures
import hashlib
import inspect
import json
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
import structlog
from django.conf import settings
from django.utils import timezone
from opentelemetry.trace import Status, StatusCode

from agentcc.services.credential_manager import decrypt_token  # noqa: F401
from ee.falcon_ai import outbound
from ee.falcon_ai._ssrf_compat import (
    EndpointPolicy,
    SsrfBlocked,
    model_endpoint_policy,
)
from ee.falcon_ai.credentials import (
    AUTH_REQUIRED,
    FalconCredentialError,
    decrypt_falcon_token,
)
from ee.falcon_ai.models import CONNECTOR_CHANGED, TOOL_WARNING_PREFIX, ConnectorChanged
from ee.falcon_ai.oauth_registration import save_connector
from ee.falcon_ai.url_fetcher import _names_a_public_host
from tfc.ee_loader import is_cloud_env
from tfc.telemetry import get_tracer, get_tracer_provider
from tfc.telemetry.llm_spans import create_tool_span

_DEFAULT_DECRYPT_TOKEN = decrypt_token
logger = structlog.get_logger(__name__)

TOKEN_REFRESH_TIMEOUT = "The connector's token refresh timed out."


class TokenRefreshTimeout(Exception):
    """Building the auth headers, which may refresh an OAuth token, did not
    finish within the total deadline."""


def _endpoint_for_log(url: str) -> str:
    parsed = urlparse(url)
    return parsed._replace(
        netloc=parsed.netloc.rpartition("@")[2], params="", query="", fragment=""
    ).geturl()


def _fallback_error(outside_the_protocol, last_error):
    """Prefer the final endpoint's actionable failure over an earlier web page."""
    if isinstance(last_error, httpx.TimeoutException) or (
        isinstance(last_error, httpx.HTTPStatusError)
        and (
            last_error.response.status_code in (401, 403)
            or last_error.response.status_code >= 500
        )
    ):
        return last_error
    return outside_the_protocol or last_error


def _safe_endpoint_error(exc: Exception) -> Exception:
    """Keep the status and retry category, not a transport's URL-bearing text."""
    if isinstance(
        exc,
        (
            outbound.ResponseTooLarge,
            outbound.ResponseEncoded,
            NotAConnectorAnswer,
            ConnectorAddressRefused,
        ),
    ):
        # Their text is fixed and names why the answer was not read, so the
        # caller's failure_message() can still tell them apart.
        return exc
    message = outbound.failure_message(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return httpx.HTTPStatusError(
            message, request=exc.request, response=exc.response
        )
    error_types = (SsrfBlocked, httpx.TimeoutException, httpx.HTTPError, ValueError)
    for error_type in error_types:
        if isinstance(exc, error_type):
            return error_type(message)
    return RuntimeError(message)


@contextmanager
def _safe_telemetry_context(context, default=None):
    """Prevent telemetry context failures from breaking MCP tool calls."""
    try:
        value = context.__enter__()
    except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
        logger.debug(
            "mcp_telemetry_context_enter_failed",
            error_type=type(error).__name__,
        )
        yield default
        return

    try:
        yield value
    except BaseException as error:
        try:
            context.__exit__(type(error), error, error.__traceback__)
        except Exception as telemetry_error:  # noqa: BLE001 - telemetry must not break tool calls
            logger.debug(
                "mcp_telemetry_context_exit_failed",
                error_type=type(telemetry_error).__name__,
            )
        raise
    else:
        try:
            context.__exit__(None, None, None)
        except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
            logger.debug(
                "mcp_telemetry_context_exit_failed",
                error_type=type(error).__name__,
            )


def _mcp_request_error_message(error: BaseException, connector) -> str:
    """User-facing error message for a failed MCP discovery/test call."""
    if isinstance(error, (SsrfBlocked, ConnectorAddressRefused)):
        return outbound.URL_NOT_ALLOWED
    if isinstance(
        error,
        (outbound.ResponseTooLarge, outbound.ResponseEncoded, httpx.TimeoutException),
    ):
        return outbound.failure_message(error)
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status == 401:
            if getattr(connector, "auth_type", None) == "api_key":
                return (
                    "The connector rejected the API key. Check the key and try again."
                )
            if getattr(connector, "auth_type", None) == "bearer":
                return "The connector rejected the API key or bearer token. Check it and try again."
            return "Sign in to use this connector."
        if status == 403:
            return (
                "The connector denied access. Check your credentials and permissions."
            )
        if 500 <= status < 600:
            return f"The connector server returned an error (HTTP {status}). Try again later."
    return "MCP request failed"


AMBIGUOUS_OUTCOME_ERROR = (
    "MCP tool call outcome is unknown because the remote server timed out or "
    "returned a server error. Please check the remote system before retrying "
    "to avoid duplicate changes."
)


def _is_ambiguous_tool_error(error: BaseException) -> bool:
    """Return True when the request may have reached the remote server."""
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return False
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return isinstance(
        error,
        (httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError),
    )


def _is_safe_to_retry_tool(connector, tool_name: str) -> bool:
    """Return True only when MCP tool annotations mark the tool safe to repeat."""
    tools_cache = (
        getattr(connector, "discovered_tools", None)
        or getattr(connector, "tools_cache", None)
        or []
    )
    for entry in tools_cache:
        if isinstance(entry, dict) and entry.get("name") == tool_name:
            annotations = entry.get("annotations")
            if isinstance(annotations, dict):
                return (
                    annotations.get("readOnlyHint") is True
                    or annotations.get("idempotentHint") is True
                )
            return False
    return False


def _tool_call_error_content(error: BaseException) -> str:
    """Model-facing error content for a failed MCP tool call."""
    if isinstance(error, (outbound.ResponseTooLarge, outbound.ResponseEncoded)):
        return outbound.failure_message(error)
    if _is_ambiguous_tool_error(error):
        return AMBIGUOUS_OUTCOME_ERROR
    return "MCP tool call failed"


OAUTH_SIGN_IN_AGAIN = (
    "Your OAuth sign-in for this connector expired or could not be refreshed. "
    "Please sign in again."
)


class OAuthReauthRequired(RuntimeError):
    """The connector's OAuth token could not be obtained or refreshed.

    Callers fail closed with ``OAUTH_SIGN_IN_AGAIN`` without sending a
    request to the MCP server.
    """

    def __init__(self) -> None:
        super().__init__(OAUTH_SIGN_IN_AGAIN)


class _RecheckFailed(Exception):
    """Internal wrapper so a recheck error aborts fallbacks and retries."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__()
        self.cause: BaseException = cause


class AttemptRefused(Exception):
    """Raised by a before_send hook when an attempt may no longer be sent."""


class ConnectorAddressRefused(ValueError):
    """A connector address this deployment does not call."""


def on_future_agi_cloud():
    """Whether this deployment is Future AGI Cloud, read the way the address
    check reads it."""
    deployment = (
        getattr(settings, "CLOUD_DEPLOYMENT", None) if settings.configured else None
    )
    return is_cloud_env(deployment)


def check_connector_call_address(url):
    """Refuse, before any lookup, an address this deployment does not call.

    On Future AGI Cloud a connector is called over https:// only. Where only
    public addresses are allowed, a host that no public server has is not
    looked up. The addresses the host resolves to are checked by the address
    check's client when it connects.
    """
    if on_future_agi_cloud() and urlparse(url).scheme.lower() != "https":
        raise ConnectorAddressRefused("https:// is required on Future AGI Cloud")
    if (
        model_endpoint_policy() is EndpointPolicy.PUBLIC_ONLY
        and not _names_a_public_host(url)
    ):
        raise ConnectorAddressRefused("the host is not a public name")


NOT_A_CONNECTOR = (
    "This server answered, but not as a connector. Check the server address."
)


class NotAConnectorAnswer(ValueError):
    """A server answered, but not with an answer of the connector protocol."""


class WebPageAnswer(NotAConnectorAnswer):
    """An HTML page can temporarily replace a working connector."""


def _connector_answer(data, request_id):
    """``data`` when it is a JSON-RPC 2.0 answer to the request ``request_id``
    that carries a result or an error; otherwise NotAConnectorAnswer."""
    if (
        isinstance(data, dict)
        and data.get("jsonrpc") == "2.0"
        and (
            data.get("id") == request_id or ("error" in data and data.get("id") is None)
        )
        and ("result" in data or "error" in data)
    ):
        return data
    raise NotAConnectorAnswer("not an answer of the connector protocol")


def _carries(data, name):
    """Whether a connector's answer has a result that carries a ``name`` list."""
    result = data.get("result")
    return isinstance(result, dict) and isinstance(result.get(name), list)


def _result_carrying(data, name):
    """The result of a connector's answer, which carries a ``name`` list.

    A connector's error answer is a failed request; a result without the list
    is not an answer the call can use.
    """
    if "result" not in data:
        raise RuntimeError("the connector answered with an error")
    if not _carries(data, name):
        raise NotAConnectorAnswer("the result does not carry what the call needs")
    return data["result"]


HEADER_RESAVE_REQUIRED = (
    "This connector's credential header name is not allowed. "
    "Re-save the connector with an allowed API key header."
)


class MCPConnectorProxy:
    """Proxy for calling tools on external MCP servers.

    Sessions are cached per connector (id, URL, transport and a hash of its
    credential) to avoid reinitializing on every call. Connectors that share a
    URL each keep their own session, and a changed URL, transport or credential
    opens a new session.
    """

    TIMEOUT = 30.0  # seconds per call
    TOKEN_REFRESH_DEADLINE = (
        20.0  # seconds; caps OAuth refresh + lock wait off the loop
    )
    _request_id = 0
    # Cache: (connector_id, connector_url, transport, credential_hash)
    #     -> (session_id, endpoint_url)
    #
    # Session cache is process-level (not shared across workers).
    # In multi-worker deployments (e.g., gunicorn with multiple workers),
    # each worker maintains its own cache. This is intentional -- sessions
    # are lightweight and duplicate init is harmless.
    _session_cache: dict = {}
    background_analysis: Any = None

    @staticmethod
    def _holds_credentials(connector) -> bool:
        return any(
            getattr(connector, field, "")
            for field in (
                "auth_header_value",
                "oauth_access_token",
                "oauth_refresh_token",
            )
        )

    def _check_background(self):
        guard = getattr(self, "background_analysis", None)
        if guard is not None:
            guard.check()

    async def _check_background_async(self):
        guard = getattr(self, "background_analysis", None)
        if guard is not None:
            await guard.checkpoint()

    def _background_timeout(self, timeout):
        guard = getattr(self, "background_analysis", None)
        return min(timeout, max(0.001, guard.remaining)) if guard else timeout

    def _get_telemetry_tracer(self):
        """Return the telemetry tracer when OpenTelemetry is available."""
        try:
            if get_tracer_provider() is None:
                return None
            return get_tracer(__name__)
        except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
            logger.debug(
                "mcp_telemetry_unavailable",
                error_type=type(error).__name__,
            )
            return None

    def _get_attempt_span_id(self, span):
        """Return the current span ID in hexadecimal format."""
        if span is None:
            return None
        try:
            span_context = span.get_span_context()
            if span_context.is_valid:
                return format(span_context.span_id, "016x")
        except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
            logger.debug(
                "mcp_telemetry_span_id_unavailable",
                error_type=type(error).__name__,
            )
        return None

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

        parsed = urlparse(connector.server_url)
        path = parsed.path.rstrip("/")
        # Keep the configured endpoint as before: a slash before the query is
        # part of its path, while a terminal slash on a bare path was trimmed.
        original = parsed._replace(fragment="")
        # Parsing drops an empty "?" or "#", so check the configured text: a
        # delimiter after the path (even with nothing after it) keeps the path.
        after_host = connector.server_url.split(parsed.netloc, 1)[-1]
        if not any(mark in after_host for mark in "?;#"):
            original = original._replace(path=path)
        url = original.geturl()
        if path.endswith("/mcp"):
            return [url]

        if connector.transport == "sse":
            mcp_path = path.removesuffix("/sse") + "/mcp"
            return [original._replace(path=mcp_path).geturl(), url]
        return [url, original._replace(path=path + "/mcp").geturl()]

    def _parse_sse_lines(self, lines, request_id=None):
        """Extract the matching JSON-RPC response from SSE event lines.

        In an event stream, the answer is the response (``result`` or
        ``error``) carrying ``request_id``, or an ``error`` with a null id;
        notifications, server requests and other ids are skipped. A stream
        that ends without it raises ``NotAConnectorAnswer`` (a ``ValueError``
        subclass). ``request_id=None`` takes the first response.
        """
        for _name, data in self._sse_events([*lines, ""], float("inf")):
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
        raise NotAConnectorAnswer("no answer to the request in the event stream")

    def _parse_body(self, content_type: str, body: bytes, request_id=None):
        """Parse a bounded MCP response body (JSON or SSE-wrapped JSON-RPC)."""
        if "text/event-stream" in content_type:
            text = body.decode("utf-8", errors="replace")
            return self._parse_sse_lines(text.splitlines(), request_id)
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            media_type = content_type.partition(";")[0].strip().lower()
            if media_type in {"text/html", "application/xhtml+xml"} or body.lstrip()[
                :14
            ].lower().startswith((b"<!doctype html", b"<html")):
                raise WebPageAnswer("the server returned a web page") from None
            raise

    def _parse_response(self, response, request_id=None):
        """Parse an MCP response — handles both JSON and SSE-wrapped JSON-RPC."""
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            return self._parse_sse_lines(response.text.splitlines(), request_id)
        return response.json()

    def _post_jsonrpc(self, url, payload, headers, timeout=None):
        """POST a JSON-RPC request and return the parsed response.

        Raises on HTTP errors, non-JSON responses, compressed/oversized bodies
        (past ``outbound.MAX_RESPONSE_BYTES``), and answers that are not a
        JSON-RPC 2.0 answer to this request.
        """
        timeout = timeout or self.TIMEOUT
        self._check_background()
        check_connector_call_address(url)
        req_headers = {"Accept-Encoding": "identity", **(headers or {})}
        with outbound.client(self._background_timeout(timeout)) as client:
            with client.stream(
                "POST", url, json=payload, headers=req_headers
            ) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                body = outbound.read_body(response)
        request_id = payload.get("id")
        answer = self._parse_body(content_type, body, request_id)
        return _connector_answer(answer, request_id)

    async def _async_post_jsonrpc(self, url, payload, headers, timeout=None):
        """Async version of _post_jsonrpc with bounded body reading."""
        timeout = timeout or self.TIMEOUT
        check_connector_call_address(url)
        req_headers = {"Accept-Encoding": "identity", **(headers or {})}
        async with outbound.async_client(self._background_timeout(timeout)) as client:
            await self._check_background_async()
            async with client.stream(
                "POST",
                url,
                json=payload,
                headers=req_headers,
            ) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                body = await outbound.aread_body(response)
        request_id = payload.get("id")
        answer = self._parse_body(content_type, body, request_id)
        return _connector_answer(answer, request_id)

    def _initialize_session(
        self, url, headers, timeout=None, before_send=None, connector=None
    ):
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
        self._check_background()
        connector, headers = self._prepare_attempt(before_send, connector, headers)
        check_connector_call_address(url)
        req_headers = {**(headers or {}), "Accept-Encoding": "identity"}
        with outbound.client(self._background_timeout(timeout)) as client:
            with client.stream(
                "POST", url, json=init_payload, headers=req_headers
            ) as response:
                response.raise_for_status()
                session_id = response.headers.get("mcp-session-id")

            # Send initialized notification (no id = notification)
            self._check_background()
            connector, headers = self._prepare_attempt(before_send, connector, headers)
            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_headers = {**(headers or {}), "Accept-Encoding": "identity"}
            if session_id:
                notif_headers["Mcp-Session-Id"] = session_id
            with client.stream("POST", url, json=notif_payload, headers=notif_headers):
                pass

        return session_id

    async def _async_initialize_session(
        self, url, headers, timeout=None, before_send=None, connector=None
    ):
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
        check_connector_call_address(url)
        async with outbound.async_client(self._background_timeout(timeout)) as client:
            await self._check_background_async()
            connector, headers = await self._async_prepare_attempt(
                before_send, connector, headers
            )
            req_headers = {**(headers or {}), "Accept-Encoding": "identity"}
            async with client.stream(
                "POST",
                url,
                json=init_payload,
                headers=req_headers,
            ) as response:
                response.raise_for_status()
                session_id = response.headers.get("mcp-session-id")

            await self._check_background_async()
            connector, headers = await self._async_prepare_attempt(
                before_send, connector, headers
            )
            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_headers = {**(headers or {}), "Accept-Encoding": "identity"}
            if session_id:
                notif_headers["Mcp-Session-Id"] = session_id
            async with client.stream(
                "POST",
                url,
                json=notif_payload,
                headers=notif_headers,
            ):
                pass

            return session_id

    @staticmethod
    def _credential_fingerprint(connector):
        """SHA-256 over the connector's auth settings as stored.

        Changes whenever the auth type, header name, header value or OAuth
        access token changes, so a session opened with one credential is not
        reused with another.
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
        share a remote session, plus its transport and a hash of its current
        credential. ``None`` when the connector has no id."""
        connector_id = getattr(connector, "id", None)
        if connector_id is None:
            connector_id = getattr(connector, "pk", None)
        if connector_id is None:
            return None
        return (
            str(connector_id),
            connector.server_url,
            str(getattr(connector, "transport", "") or ""),
            MCPConnectorProxy._credential_fingerprint(connector),
        )

    def _session_key(self, connector):
        """A session belongs to one connector at one address with one credential."""
        return self._session_cache_key(connector)

    def _drop_other_sessions(self, cache_key):
        """Drop entries kept for this connector under an older URL,
        transport or credential."""
        for key in list(self._session_cache):
            if key[0] == cache_key[0] and key != cache_key:
                self._session_cache.pop(key, None)

    def _get_cached_session(self, connector):
        """Get cached session for a connector, if any."""
        cache_key = self._session_cache_key(connector)
        if cache_key is None:
            return None, None
        cached = self._session_cache.get(cache_key)
        if cached:
            return cached  # (session_id, endpoint_url)
        self._drop_other_sessions(cache_key)
        return None, None

    def _cache_session(self, connector, session_id, url):
        """Cache a successful session for reuse and drop stale credential entries."""
        cache_key = self._session_cache_key(connector)
        if session_id and cache_key is not None:
            self._drop_other_sessions(cache_key)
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

    async def _async_apply_refreshed_connector(self, connector, headers, refreshed):
        if refreshed is None:
            return connector, headers
        from channels.db import database_sync_to_async

        if connector is None:
            return refreshed, await database_sync_to_async(self._build_headers)(
                refreshed
            )
        old_fp = self._credential_fingerprint(connector)
        if self._credential_fingerprint(refreshed) != old_fp:
            headers = await database_sync_to_async(self._build_headers)(refreshed)
        return refreshed, headers

    def _prepare_attempt(self, before_send, connector, headers):
        if not before_send:
            return connector, headers
        try:
            refreshed = before_send()
        except (
            AttemptRefused,
            ConnectorChanged,
            FalconCredentialError,
            OAuthReauthRequired,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 - abort retries on check error
            raise _RecheckFailed(exc) from exc
        return self._apply_refreshed_connector(connector, headers, refreshed)

    async def _async_prepare_attempt(self, before_send, connector, headers):
        if not before_send:
            return connector, headers
        try:
            refreshed = await before_send()
        except (
            AttemptRefused,
            ConnectorChanged,
            FalconCredentialError,
            OAuthReauthRequired,
        ):
            raise
        except Exception as exc:  # noqa: BLE001 - abort retries on check error
            raise _RecheckFailed(exc) from exc
        return await self._async_apply_refreshed_connector(
            connector, headers, refreshed
        )

    def _post_with_fallback(
        self,
        connector,
        payload,
        headers,
        timeout=None,
        needs=None,
        before_send=None,
        allow_fallback_on_ambiguous=True,
    ):
        """Try posting to each candidate URL, returning first success.

        Uses cached sessions when available to skip re-initialization.
        Returns (url, data) tuple on success. After a fresh request the success
        line is logged only for an answer whose result carries the ``needs``
        list. When no candidate succeeds, _fallback_error chooses the cause
        to report or retry.
        """
        try:
            return self._post_with_fallback_attempt(
                connector,
                payload,
                headers,
                timeout=timeout,
                needs=needs,
                before_send=before_send,
                allow_fallback_on_ambiguous=allow_fallback_on_ambiguous,
            )
        except _RecheckFailed as exc:
            raise exc.cause from None

    def _post_with_fallback_attempt(
        self,
        connector,
        payload,
        headers,
        timeout=None,
        needs=None,
        before_send=None,
        allow_fallback_on_ambiguous=True,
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
                if e.response.status_code not in (400, 401, 403, 404):
                    raise _safe_endpoint_error(e) from None
                # Session expired or unknown to the server — try a fresh init.
                self._clear_session(connector)
            except (SsrfBlocked, httpx.HTTPError, ValueError) as e:
                raise _safe_endpoint_error(e) from None

        # No cache or cache miss — try URLs with initialization
        urls = self._get_endpoint_urls(connector)
        last_error: Exception = RuntimeError("No MCP endpoint configured.")
        outside_the_protocol = None
        for url in urls:
            log_url = _endpoint_for_log(url)
            connector, headers = self._prepare_attempt(before_send, connector, headers)
            if self._holds_credentials(connector) and url.rstrip(
                "/"
            ) != connector.server_url.rstrip("/"):
                continue
            try:
                data = self._post_jsonrpc(url, payload, headers, timeout)
                if _carries(data, needs):
                    logger.debug(
                        "mcp_endpoint_success",
                        url=log_url,
                        connector=connector.name,
                    )
                return url, data
            except (
                AttemptRefused,
                ConnectorChanged,
                FalconCredentialError,
                OAuthReauthRequired,
                _RecheckFailed,
            ):
                raise
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 405):
                    try:
                        session_id = self._initialize_session(
                            url,
                            headers,
                            timeout,
                            before_send=before_send,
                            connector=connector,
                        )
                        connector, headers = self._prepare_attempt(
                            before_send, connector, headers
                        )
                        sess_headers = {**headers}
                        if session_id:
                            sess_headers["Mcp-Session-Id"] = session_id
                        data = self._post_jsonrpc(url, payload, sess_headers, timeout)
                        if _carries(data, needs):
                            logger.debug(
                                "mcp_endpoint_success",
                                url=log_url,
                                connector=connector.name,
                            )
                        # Cache this session for future calls
                        self._cache_session(connector, session_id, url)
                        return url, data
                    except (
                        AttemptRefused,
                        ConnectorChanged,
                        FalconCredentialError,
                        OAuthReauthRequired,
                        _RecheckFailed,
                    ):
                        raise
                    except Exception as init_err:  # noqa: BLE001
                        logger.debug(
                            "mcp_init_then_request_failed",
                            connector_id=self._connector_log_id(connector),
                            error_type=type(init_err).__name__,
                            error_class=type(init_err).__name__,
                        )
                        if not allow_fallback_on_ambiguous and _is_ambiguous_tool_error(
                            init_err
                        ):
                            raise _safe_endpoint_error(init_err) from None
                        last_error = _safe_endpoint_error(init_err)
                else:
                    logger.debug(
                        "mcp_endpoint_attempt_failed",
                        connector_id=self._connector_log_id(connector),
                        error_type=type(e).__name__,
                        error_class=type(e).__name__,
                    )
                    if not allow_fallback_on_ambiguous and _is_ambiguous_tool_error(e):
                        raise _safe_endpoint_error(e) from None
                    last_error = _safe_endpoint_error(e)
            except Exception as e:  # noqa: BLE001
                logger.debug(
                    "mcp_endpoint_attempt_failed",
                    connector_id=self._connector_log_id(connector),
                    error_type=type(e).__name__,
                    error_class=type(e).__name__,
                )
                if not allow_fallback_on_ambiguous and _is_ambiguous_tool_error(e):
                    raise _safe_endpoint_error(e) from None
                last_error = _safe_endpoint_error(e)
            if isinstance(last_error, NotAConnectorAnswer):
                outside_the_protocol = last_error
        if self._legacy_sse_applies(connector, last_error):
            try:
                data = self._legacy_sse_exchange(
                    connector, payload, headers, timeout, before_send=before_send
                )
            except AttemptRefused:
                raise
            except Exception as e:  # noqa: BLE001
                raise _safe_endpoint_error(e) from None
            return connector.server_url, data
        raise _fallback_error(outside_the_protocol, last_error)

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
        name = "message"
        data: list[str] = []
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

    MAX_SSE_LINE_BYTES = outbound.MAX_RESPONSE_BYTES  # align with Streamable HTTP cap

    @staticmethod
    def _normalized_origin(url: str) -> tuple[str, str, int | None]:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        default_port = {"http": 80, "https": 443}.get(scheme)
        port = parsed.port if parsed.port is not None else default_port
        return (scheme, host, port)

    def _iter_bounded_sse_lines(self, stream, deadline, cancelled=None):
        """Yield SSE lines up to response byte and per-line caps."""
        outbound.check_body_headers(stream)
        limit = outbound.MAX_RESPONSE_BYTES
        line_limit = min(self.MAX_SSE_LINE_BYTES, limit)
        total_bytes = 0
        buf = bytearray()
        scan_from = 0
        for chunk in stream.iter_bytes():
            if cancelled is not None and cancelled.is_set():
                raise AttemptRefused("MCP request cancelled")
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("event stream deadline passed")
            self._check_background()
            total_bytes += len(chunk)
            if total_bytes > limit:
                raise outbound.ResponseTooLarge()
            if not chunk:
                continue
            buf.extend(chunk)
            while True:
                lf = buf.find(b"\n", scan_from)
                cr = (
                    buf.find(b"\r", scan_from, lf)
                    if lf != -1
                    else buf.find(b"\r", scan_from)
                )
                if cr != -1:
                    if cr + 1 == len(buf):
                        if cr > line_limit:
                            raise outbound.ResponseTooLarge()
                        scan_from = cr
                        break
                    step = 2 if buf[cr + 1 : cr + 2] == b"\n" else 1
                    line = bytes(buf[:cr])
                    del buf[: cr + step]
                    scan_from = 0
                elif lf != -1:
                    line = bytes(buf[:lf])
                    del buf[: lf + 1]
                    scan_from = 0
                else:
                    if len(buf) > line_limit:
                        raise outbound.ResponseTooLarge()
                    scan_from = len(buf)
                    break
                if len(line) > line_limit:
                    raise outbound.ResponseTooLarge()
                yield line.decode("utf-8", errors="replace")
        if buf:
            if buf.endswith(b"\r"):
                buf = buf[:-1]
            if len(buf) > line_limit:
                raise outbound.ResponseTooLarge()
            yield bytes(buf).decode("utf-8", errors="replace")

    def _legacy_sse_exchange(
        self,
        connector,
        payload,
        headers,
        timeout=None,
        before_send=None,
        cancelled=None,
        deadline=None,
    ):
        """Send ``payload`` over the legacy HTTP+SSE transport and return the
        reply: open the GET event stream at the configured URL, post the
        initialize handshake and ``payload`` to the message endpoint the
        stream advertises (same origin only), and read each reply, matched by
        request id, from the stream."""
        timeout = timeout or self.TIMEOUT
        if deadline is None:
            deadline = time.monotonic() + self._background_timeout(timeout)
        url = connector.server_url

        def check_send():
            if cancelled is not None and cancelled.is_set():
                raise AttemptRefused("MCP request cancelled")
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("event stream deadline passed")
            self._check_background()
            if before_send:
                before_send()

        check_send()
        check_connector_call_address(url)
        stream_headers = {
            **{
                k: v
                for k, v in (headers or {}).items()
                if k.lower() not in ("content-type", "accept-encoding")
            },
            "Accept": "text/event-stream",
            "Accept-Encoding": "identity",
        }
        post_headers = {
            **{
                k: v
                for k, v in (headers or {}).items()
                if k.lower() != "accept-encoding"
            },
            "Accept-Encoding": "identity",
        }
        with outbound.client(self._background_timeout(timeout)) as client:
            with client.stream("GET", url, headers=stream_headers) as stream:
                stream.raise_for_status()
                lines = self._iter_bounded_sse_lines(
                    stream, deadline, cancelled=cancelled
                )
                events = self._sse_events(lines, deadline)
                endpoint = next((d for n, d in events if n == "endpoint"), None)
                if not endpoint:
                    raise ValueError("No message endpoint in the event stream")
                endpoint = urljoin(url, endpoint.strip())
                if self._normalized_origin(endpoint) != self._normalized_origin(url):
                    raise ValueError("Message endpoint is on another origin")
                check_connector_call_address(endpoint)

                def send(message):
                    check_send()
                    with client.stream(
                        "POST", endpoint, json=message, headers=post_headers
                    ) as response:
                        response.raise_for_status()
                        outbound.read_body(response)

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
        self,
        connector,
        payload,
        headers,
        timeout=None,
        needs=None,
        before_send=None,
        allow_fallback_on_ambiguous=True,
    ):
        """Async version of _post_with_fallback with session caching."""
        try:
            return await self._async_post_with_fallback_attempt(
                connector,
                payload,
                headers,
                timeout=timeout,
                needs=needs,
                before_send=before_send,
                allow_fallback_on_ambiguous=allow_fallback_on_ambiguous,
            )
        except _RecheckFailed as exc:
            raise exc.cause from None

    async def _async_post_with_fallback_attempt(
        self,
        connector,
        payload,
        headers,
        timeout=None,
        needs=None,
        before_send=None,
        allow_fallback_on_ambiguous=True,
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
                if e.response.status_code not in (400, 401, 403, 404):
                    raise _safe_endpoint_error(e) from None
                self._clear_session(connector)
            except (SsrfBlocked, httpx.HTTPError, ValueError) as e:
                raise _safe_endpoint_error(e) from None

        urls = self._get_endpoint_urls(connector)
        last_error: Exception = RuntimeError("No MCP endpoint configured.")
        outside_the_protocol = None
        for url in urls:
            log_url = _endpoint_for_log(url)
            connector, headers = await self._async_prepare_attempt(
                before_send, connector, headers
            )
            if self._holds_credentials(connector) and url.rstrip(
                "/"
            ) != connector.server_url.rstrip("/"):
                continue
            try:
                data = await self._async_post_jsonrpc(url, payload, headers, timeout)
                if _carries(data, needs):
                    logger.debug(
                        "mcp_endpoint_success",
                        url=log_url,
                        connector=connector.name,
                    )
                return url, data
            except (
                AttemptRefused,
                ConnectorChanged,
                FalconCredentialError,
                OAuthReauthRequired,
                _RecheckFailed,
            ):
                raise
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 405):
                    try:
                        session_id = await self._async_initialize_session(
                            url,
                            headers,
                            timeout,
                            before_send=before_send,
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
                        if _carries(data, needs):
                            logger.debug(
                                "mcp_endpoint_success",
                                url=log_url,
                                connector=connector.name,
                            )
                        self._cache_session(connector, session_id, url)
                        return url, data
                    except (
                        AttemptRefused,
                        ConnectorChanged,
                        FalconCredentialError,
                        OAuthReauthRequired,
                        _RecheckFailed,
                    ):
                        raise
                    except Exception as init_err:  # noqa: BLE001
                        logger.debug(
                            "mcp_init_then_request_failed",
                            connector_id=self._connector_log_id(connector),
                            error_type=type(init_err).__name__,
                            error_class=type(init_err).__name__,
                        )
                        if not allow_fallback_on_ambiguous and _is_ambiguous_tool_error(
                            init_err
                        ):
                            raise _safe_endpoint_error(init_err) from None
                        last_error = _safe_endpoint_error(init_err)
                else:
                    logger.debug(
                        "mcp_endpoint_attempt_failed",
                        connector_id=self._connector_log_id(connector),
                        error_type=type(e).__name__,
                        error_class=type(e).__name__,
                    )
                    if not allow_fallback_on_ambiguous and _is_ambiguous_tool_error(e):
                        raise _safe_endpoint_error(e) from None
                    last_error = _safe_endpoint_error(e)
            except Exception as e:  # noqa: BLE001
                logger.debug(
                    "mcp_endpoint_attempt_failed",
                    connector_id=self._connector_log_id(connector),
                    error_type=type(e).__name__,
                    error_class=type(e).__name__,
                )
                if not allow_fallback_on_ambiguous and _is_ambiguous_tool_error(e):
                    raise _safe_endpoint_error(e) from None
                last_error = _safe_endpoint_error(e)
            if isinstance(last_error, NotAConnectorAnswer):
                outside_the_protocol = last_error
        if self._legacy_sse_applies(connector, last_error):
            loop = asyncio.get_running_loop()
            cancelled = threading.Event()
            exchange_deadline = time.monotonic() + self._background_timeout(
                timeout or self.TIMEOUT
            )

            def legacy_before_send() -> None:
                if cancelled.is_set() or loop.is_closed():
                    raise AttemptRefused("MCP request cancelled")

                async def _invoke() -> None:
                    if before_send is None:
                        return
                    result = before_send()
                    if inspect.isawaitable(result):
                        await result

                try:
                    future = asyncio.run_coroutine_threadsafe(_invoke(), loop)
                except RuntimeError as err:
                    if cancelled.is_set() or loop.is_closed():
                        raise AttemptRefused("MCP request cancelled") from err
                    raise
                while True:
                    if cancelled.is_set():
                        future.cancel()
                        raise AttemptRefused("MCP request cancelled")
                    remaining = exchange_deadline - time.monotonic()
                    if remaining <= 0:
                        future.cancel()
                        raise httpx.ReadTimeout("event stream deadline passed")
                    try:
                        future.result(timeout=min(0.05, remaining))
                        return
                    except concurrent.futures.TimeoutError:
                        continue

            # The legacy exchange is blocking; run it off the event loop.
            try:
                data = await asyncio.to_thread(
                    self._legacy_sse_exchange,
                    connector,
                    payload,
                    headers,
                    timeout,
                    before_send=legacy_before_send if before_send is not None else None,
                    cancelled=cancelled,
                    deadline=exchange_deadline,
                )
            except AttemptRefused:
                raise
            except Exception as e:  # noqa: BLE001
                raise _safe_endpoint_error(e) from None
            finally:
                cancelled.set()
            return connector.server_url, data
        raise _fallback_error(outside_the_protocol, last_error)

    MAX_TOOL_PAGES = 100
    MAX_PAGED_ITEMS = 1000
    PAGED_DISCOVERY_DEADLINE = 60.0  # seconds across all discovery pages

    def _paged_list_payload(self, method: str, cursor=None):
        """Build a paginated JSON-RPC list request for ``method``."""
        params = {"cursor": cursor} if cursor else {}
        return {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params,
        }

    def _tools_list_payload(self, cursor=None):
        """A ``tools/list`` request, for the page after ``cursor`` if given."""
        return self._paged_list_payload("tools/list", cursor)

    def _extract_list_page(self, data, result_key: str, cursors: set[str]):
        """Return ``(items, next_cursor)`` from one paginated MCP list response."""
        self._raise_on_rpc_error(data)
        result = _result_carrying(data, result_key)
        cursor = result.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            cursor = None
        elif cursor in cursors or len(cursors) + 1 >= self.MAX_TOOL_PAGES:
            raise ValueError(f"The MCP server's {result_key} list does not end")
        else:
            cursors.add(cursor)
        return result[result_key], cursor

    def _tools_page(self, data, cursors):
        """Return ``(tools, next_cursor)`` from one ``tools/list`` answer.

        ``next_cursor`` is ``None`` on the last page. Raises on a JSON-RPC
        error, and ``ValueError`` when the catalog does not end: a cursor
        seen before (recorded in ``cursors``) or more than
        ``MAX_TOOL_PAGES`` pages.
        """
        return self._extract_list_page(data, "tools", cursors)

    def _append_page(self, items, page, label, skipped):
        # Count everything advertised, even definitions we won't retain.
        count = len(items) + len(page) + (len(skipped) if skipped is not None else 0)
        if count > self.MAX_PAGED_ITEMS:
            raise ValueError(
                f"MCP {label} list exceeds maximum item count "
                f"({count} > {self.MAX_PAGED_ITEMS})"
            )
        if skipped is None:
            items.extend(page)
        else:
            for tool in page:
                if (
                    len(json.dumps(tool, default=str).encode("utf-8"))
                    > self._MAX_TOOL_SCHEMA_BYTES
                ):
                    # Show only a bounded identifier, never a remote description.
                    name = tool.get("name") if isinstance(tool, dict) else None
                    skipped.append(
                        re.sub(r"[^a-zA-Z0-9_.-]", "_", name[:128])
                        if isinstance(name, str) and name
                        else "(unnamed)"
                    )
                else:
                    items.append(tool)
        self._validate_payload_items_size(items, label=label)

    def _paged_list_sync(
        self,
        connector,
        headers,
        *,
        method: str,
        result_key: str,
        skipped: list[str] | None = None,
    ):
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        cursors: set[str] = set()
        deadline = time.monotonic() + self._background_timeout(
            self.PAGED_DISCOVERY_DEADLINE
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise httpx.ReadTimeout(f"MCP {result_key} discovery deadline passed")
            payload = self._paged_list_payload(method, cursor)
            _url, data = self._post_with_fallback(
                connector,
                payload,
                headers,
                timeout=min(self.TIMEOUT, remaining),
                needs=result_key,
            )
            page, cursor = self._extract_list_page(data, result_key, cursors)
            self._append_page(items, page, result_key, skipped)
            if cursor is None:
                return items

    async def _paged_list_async(
        self,
        connector,
        headers,
        *,
        method: str,
        result_key: str,
        skipped: list[str] | None = None,
    ):
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        cursors: set[str] = set()
        deadline = time.monotonic() + self._background_timeout(
            self.PAGED_DISCOVERY_DEADLINE
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise httpx.ReadTimeout(f"MCP {result_key} discovery deadline passed")
            payload = self._paged_list_payload(method, cursor)
            _url, data = await self._async_post_with_fallback(
                connector,
                payload,
                headers,
                timeout=min(self.TIMEOUT, remaining),
                needs=result_key,
            )
            page, cursor = self._extract_list_page(data, result_key, cursors)
            self._append_page(items, page, result_key, skipped)
            if cursor is None:
                return items

    def _list_tools_sync(self, connector, headers, skipped):
        """Every page of the server's tool catalog, following ``nextCursor``."""
        return self._paged_list_sync(
            connector, headers, method="tools/list", result_key="tools", skipped=skipped
        )

    async def _list_tools(self, connector, headers, skipped):
        """Async version of ``_list_tools_sync``."""
        return await self._paged_list_async(
            connector, headers, method="tools/list", result_key="tools", skipped=skipped
        )

    async def discover_tools(self, connector):
        """Discover available tools from an external MCP server.

        Sends JSON-RPC tools/list requests, following ``nextCursor`` until
        the catalog ends, and saves the tools only once every page arrived.
        Tries streamable HTTP first, falls back to SSE endpoint. If the
        connector is pointed at another server meanwhile, nothing is saved
        and the result is a failure.
        """
        try:
            headers = await self._async_build_headers(connector)
            skipped: list[str] = []
            tools = await self._list_tools(connector, headers, skipped)
            from channels.db import database_sync_to_async

            return await database_sync_to_async(self._finish_discovery)(
                connector, tools, skipped
            )
        except TokenRefreshTimeout:
            logger.warning("mcp_token_refresh_timeout", connector=connector.name)
            return {"success": False, "error": TOKEN_REFRESH_TIMEOUT}
        except ConnectorChanged:
            # A token refresh lost to another change: nothing was sent and
            # nothing is saved, the stored state included.
            return {"success": False, "error": CONNECTOR_CHANGED}
        except AttemptRefused as refused:
            from channels.db import database_sync_to_async

            message = str(refused)
            await database_sync_to_async(self._save_error)(connector, message)
            return {"success": False, "error": message}
        except FalconCredentialError:
            from channels.db import database_sync_to_async

            await database_sync_to_async(self._save_error)(connector, AUTH_REQUIRED)
            return {"success": False, "error": AUTH_REQUIRED, "code": AUTH_REQUIRED}
        except OAuthReauthRequired as e:
            from channels.db import database_sync_to_async

            message = str(e)
            await database_sync_to_async(self._save_error)(connector, message)
            return {"success": False, "error": message}
        except NotAConnectorAnswer as error:
            logger.error(
                "mcp_discovery_error",
                connector_id=self._connector_log_id(connector),
                error_type=type(error).__name__,
                error_class=type(error).__name__,
            )
            from channels.db import database_sync_to_async

            await database_sync_to_async(self._save_error)(connector, NOT_A_CONNECTOR)
            return {"success": False, "error": NOT_A_CONNECTOR}
        except Exception as error:  # noqa: BLE001 - fail closed; the cause is not exposed
            logger.error(
                "mcp_discovery_error",
                connector_id=self._connector_log_id(connector),
                error_type=type(error).__name__,
                error_class=type(error).__name__,
            )
            msg = _mcp_request_error_message(error, connector)
            from channels.db import database_sync_to_async

            await database_sync_to_async(self._save_error)(connector, msg)
            return {"success": False, "error": msg}

    def discover_tools_sync(self, connector, *, keep_known_tools=False):
        """Synchronous version for REST API views."""
        try:
            headers = self._build_headers(connector)
            skipped: list[str] = []
            tools = self._list_tools_sync(connector, headers, skipped)
            return self._finish_discovery(connector, tools, skipped)
        except ConnectorChanged:
            # A token refresh lost to another change: nothing was sent and
            # nothing is saved, the stored state included.
            return {"success": False, "error": CONNECTOR_CHANGED}
        except AttemptRefused as refused:
            message = str(refused)
            self._save_error(connector, message)
            return {"success": False, "error": message}
        except FalconCredentialError:
            self._save_error(connector, AUTH_REQUIRED)
            return {"success": False, "error": AUTH_REQUIRED, "code": AUTH_REQUIRED}
        except OAuthReauthRequired as e:
            message = str(e)
            self._save_error(connector, message)
            return {"success": False, "error": message}
        except NotAConnectorAnswer as error:
            logger.error(
                "mcp_discovery_error",
                connector_id=self._connector_log_id(connector),
                error_type=type(error).__name__,
                error_class=type(error).__name__,
            )
            self._save_error(connector, NOT_A_CONNECTOR)
            return {"success": False, "error": NOT_A_CONNECTOR}
        except Exception as error:  # noqa: BLE001 - fail closed; the cause is not exposed
            logger.error(
                "mcp_discovery_error",
                connector_id=self._connector_log_id(connector),
                error_type=type(error).__name__,
                error_class=type(error).__name__,
            )
            msg = _mcp_request_error_message(error, connector)
            # A temporary discovery failure after OAuth renewal must not
            # withdraw a previously verified catalog. Keep the error visible.
            if keep_known_tools and (
                isinstance(error, httpx.TransportError)
                or (
                    isinstance(error, httpx.HTTPStatusError)
                    and error.response.status_code >= 500
                )
                or type(error) is ValueError
            ):
                save_connector(connector, {"last_error": msg[:500]}, discard_stale=True)
            else:
                self._save_error(connector, msg)
            return {"success": False, "error": msg}

    async def execute_tool(self, connector, tool_name, params, before_send=None):
        """Execute a tool on an external MCP server.

        Returns a ToolResult-like dict with content and is_error.
        Tries streamable HTTP first, falls back to SSE endpoint.
        """
        tracer = self._get_telemetry_tracer()
        try:
            parent_context = (
                tracer.start_as_current_span(
                    "mcp.tool.call",
                    record_exception=False,
                    set_status_on_exception=False,
                )
                if tracer is not None
                else nullcontext()
            )
        except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
            logger.debug(
                "mcp_telemetry_parent_creation_failed",
                error_type=type(error).__name__,
            )
            parent_context = nullcontext()

        try:
            with _safe_telemetry_context(parent_context):
                post_before_send = before_send
                if before_send is not None:
                    refreshed = await before_send()
                    if refreshed is not None:
                        connector = refreshed
                    first_post_checked = True

                    async def _post_before_send():
                        nonlocal first_post_checked
                        if first_post_checked:
                            first_post_checked = False
                            return None
                        return await before_send()

                    post_before_send = _post_before_send

                # OAuth refresh is synchronous. Keep it off the loop so Django
                # allows the save and the background deadline can cancel promptly.
                headers = await self._async_build_headers(
                    connector, before_save=self._check_background
                )
                payload = {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": params or {},
                    },
                }

                safe_to_retry = _is_safe_to_retry_tool(connector, tool_name)
                previous_span_id = None

                for attempt in range(3):
                    failed_span_id = None
                    retry_attributes: dict[str, str] = (
                        {"fi.tool.retry_of": previous_span_id}
                        if previous_span_id
                        else {}
                    )

                    try:
                        attempt_context = (
                            create_tool_span(
                                tracer,
                                "mcp.tool.attempt",
                                tool_name=tool_name,
                                record_exception=False,
                                set_status_on_exception=False,
                                **retry_attributes,
                            )
                            if tracer is not None
                            else nullcontext(None)
                        )
                    except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
                        logger.debug(
                            "mcp_telemetry_attempt_creation_failed",
                            error_type=type(error).__name__,
                        )
                        attempt_context = nullcontext(None)

                    try:
                        with _safe_telemetry_context(attempt_context) as span:
                            try:
                                (
                                    url,
                                    data,
                                ) = await self._async_post_with_fallback_attempt(
                                    connector,
                                    payload,
                                    headers,
                                    needs="content",
                                    before_send=post_before_send,
                                    allow_fallback_on_ambiguous=safe_to_retry,
                                )
                                self._raise_on_rpc_error(data)
                            except (
                                httpx.ConnectError,
                                httpx.TimeoutException,
                                httpx.HTTPStatusError,
                            ):
                                failed_span_id = self._get_attempt_span_id(span)
                                if span is not None:
                                    try:
                                        span.set_status(
                                            Status(
                                                StatusCode.ERROR, "MCP tool call failed"
                                            )
                                        )
                                    except Exception as telemetry_error:  # noqa: BLE001 - telemetry must not break tool calls
                                        logger.debug(
                                            "mcp_telemetry_status_failed",
                                            error_type=type(telemetry_error).__name__,
                                        )
                                raise

                            result = _result_carrying(data, "content")
                            # MCP returns content as array of {type, text} blocks
                            content_blocks = result.get("content", [])
                            text_content = "\n".join(
                                block.get("text", "")
                                for block in content_blocks
                                if block.get("type") == "text"
                            )
                            is_error = result.get("isError", False)

                            if span is not None:
                                try:
                                    span.set_status(
                                        Status(
                                            StatusCode.ERROR
                                            if is_error
                                            else StatusCode.OK,
                                            "MCP tool returned an error"
                                            if is_error
                                            else None,
                                        )
                                    )
                                except Exception as telemetry_error:  # noqa: BLE001 - telemetry must not break tool calls
                                    logger.debug(
                                        "mcp_telemetry_status_failed",
                                        error_type=type(telemetry_error).__name__,
                                    )

                            return {
                                "content": text_content or json.dumps(result),
                                "is_error": is_error,
                            }

                    except (
                        httpx.ConnectError,
                        httpx.TimeoutException,
                        httpx.HTTPStatusError,
                    ) as error:
                        if attempt == 2:
                            raise
                        if not safe_to_retry:
                            if not isinstance(
                                error,
                                (
                                    httpx.ConnectError,
                                    httpx.ConnectTimeout,
                                    httpx.PoolTimeout,
                                ),
                            ):
                                raise
                        elif (
                            isinstance(error, httpx.HTTPStatusError)
                            and error.response.status_code < 500
                        ):
                            raise

                        previous_span_id = failed_span_id
                        logger.warning(
                            "mcp_tool_retry",
                            connector_id=self._connector_log_id(connector),
                            tool=tool_name,
                            attempt=attempt + 1,
                            error_type=type(error).__name__,
                        )
                        await self._check_background_async()
                        await asyncio.sleep(self._background_timeout(1))

        except TokenRefreshTimeout:
            # A background job past its own deadline reports that instead.
            await self._check_background_async()
            logger.warning(
                "mcp_token_refresh_timeout",
                connector=connector.name,
                tool=tool_name,
            )
            return {
                "content": (
                    f"Error calling {connector.name}.{tool_name}: "
                    f"{TOKEN_REFRESH_TIMEOUT}"
                ),
                "is_error": True,
            }
        except ConnectorChanged:
            await self._check_background_async()
            return self._connector_changed_tool_result(connector, tool_name)
        except OAuthReauthRequired:
            await self._check_background_async()
            return self._oauth_reauth_tool_result(connector, tool_name)
        except AttemptRefused as refused:
            await self._check_background_async()
            return {"content": str(refused), "is_error": True}
        except _RecheckFailed as exc:
            await self._check_background_async()
            return self._tool_call_error_result(connector, tool_name, exc.cause)
        except Exception as error:  # noqa: BLE001 - fail closed; the cause is not exposed
            # Access revocation takes precedence over a connector auth result.
            await self._check_background_async()
            if isinstance(error, FalconCredentialError):
                return {
                    "content": AUTH_REQUIRED,
                    "is_error": True,
                    "code": AUTH_REQUIRED,
                }
            return self._tool_call_error_result(connector, tool_name, error)

    def execute_tool_sync(self, connector, tool_name, params, before_send=None):
        """Synchronous version of execute_tool for use in threaded contexts."""
        tracer = self._get_telemetry_tracer()
        try:
            parent_context = (
                tracer.start_as_current_span(
                    "mcp.tool.call",
                    record_exception=False,
                    set_status_on_exception=False,
                )
                if tracer is not None
                else nullcontext()
            )
        except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
            logger.debug(
                "mcp_telemetry_parent_creation_failed",
                error_type=type(error).__name__,
            )
            parent_context = nullcontext()

        try:
            with _safe_telemetry_context(parent_context):
                post_before_send = before_send
                if before_send is not None:
                    refreshed = before_send()
                    if refreshed is not None:
                        connector = refreshed
                    first_post_checked = True

                    def _post_before_send():
                        nonlocal first_post_checked
                        if first_post_checked:
                            first_post_checked = False
                            return None
                        return before_send()

                    post_before_send = _post_before_send

                def _before_save():
                    self._check_background()
                    if before_send is not None:
                        before_send()

                headers = self._build_headers(connector, before_save=_before_save)
                payload = {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": params or {},
                    },
                }

                safe_to_retry = _is_safe_to_retry_tool(connector, tool_name)
                previous_span_id = None

                for attempt in range(3):
                    failed_span_id = None
                    retry_attributes: dict[str, str] = (
                        {"fi.tool.retry_of": previous_span_id}
                        if previous_span_id
                        else {}
                    )

                    try:
                        attempt_context = (
                            create_tool_span(
                                tracer,
                                "mcp.tool.attempt",
                                tool_name=tool_name,
                                record_exception=False,
                                set_status_on_exception=False,
                                **retry_attributes,
                            )
                            if tracer is not None
                            else nullcontext(None)
                        )
                    except Exception as error:  # noqa: BLE001 - telemetry must not break tool calls
                        logger.debug(
                            "mcp_telemetry_attempt_creation_failed",
                            error_type=type(error).__name__,
                        )
                        attempt_context = nullcontext(None)

                    try:
                        with _safe_telemetry_context(attempt_context) as span:
                            try:
                                url, data = self._post_with_fallback_attempt(
                                    connector,
                                    payload,
                                    headers,
                                    needs="content",
                                    before_send=post_before_send,
                                    allow_fallback_on_ambiguous=safe_to_retry,
                                )
                                self._raise_on_rpc_error(data)
                            except (
                                httpx.ConnectError,
                                httpx.TimeoutException,
                                httpx.HTTPStatusError,
                            ):
                                failed_span_id = self._get_attempt_span_id(span)
                                if span is not None:
                                    try:
                                        span.set_status(
                                            Status(
                                                StatusCode.ERROR, "MCP tool call failed"
                                            )
                                        )
                                    except Exception as telemetry_error:  # noqa: BLE001 - telemetry must not break tool calls
                                        logger.debug(
                                            "mcp_telemetry_status_failed",
                                            error_type=type(telemetry_error).__name__,
                                        )
                                raise

                            result = _result_carrying(data, "content")
                            content_blocks = result.get("content", [])
                            text_content = "\n".join(
                                block.get("text", "")
                                for block in content_blocks
                                if block.get("type") == "text"
                            )
                            is_error = result.get("isError", False)

                            if span is not None:
                                try:
                                    span.set_status(
                                        Status(
                                            StatusCode.ERROR
                                            if is_error
                                            else StatusCode.OK,
                                            "MCP tool returned an error"
                                            if is_error
                                            else None,
                                        )
                                    )
                                except Exception as telemetry_error:  # noqa: BLE001 - telemetry must not break tool calls
                                    logger.debug(
                                        "mcp_telemetry_status_failed",
                                        error_type=type(telemetry_error).__name__,
                                    )

                            return {
                                "content": text_content or json.dumps(result),
                                "is_error": is_error,
                            }

                    except (
                        httpx.ConnectError,
                        httpx.TimeoutException,
                        httpx.HTTPStatusError,
                    ) as error:
                        if attempt == 2:
                            raise
                        if not safe_to_retry:
                            if not isinstance(
                                error,
                                (
                                    httpx.ConnectError,
                                    httpx.ConnectTimeout,
                                    httpx.PoolTimeout,
                                ),
                            ):
                                raise
                        elif (
                            isinstance(error, httpx.HTTPStatusError)
                            and error.response.status_code < 500
                        ):
                            raise

                        previous_span_id = failed_span_id
                        logger.warning(
                            "mcp_tool_retry",
                            connector_id=self._connector_log_id(connector),
                            tool=tool_name,
                            attempt=attempt + 1,
                            error_type=type(error).__name__,
                        )
                        self._check_background()
                        time.sleep(self._background_timeout(1))

        except ConnectorChanged:
            self._check_background()
            return self._connector_changed_tool_result(connector, tool_name)
        except OAuthReauthRequired:
            self._check_background()
            return self._oauth_reauth_tool_result(connector, tool_name)
        except AttemptRefused as refused:
            self._check_background()
            return {"content": str(refused), "is_error": True}
        except _RecheckFailed as exc:
            self._check_background()
            return self._tool_call_error_result(connector, tool_name, exc.cause)
        except Exception as error:  # noqa: BLE001 - fail closed; the cause is not exposed
            self._check_background()
            if isinstance(error, FalconCredentialError):
                return {
                    "content": AUTH_REQUIRED,
                    "is_error": True,
                    "code": AUTH_REQUIRED,
                }
            return self._tool_call_error_result(connector, tool_name, error)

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
                connector, payload, headers, timeout=10.0, needs="tools"
            )
            self._raise_on_rpc_error(data)
            _result_carrying(data, "tools")
            return {"success": True, "status_code": 200}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except AttemptRefused as refused:
            return {"success": False, "error": str(refused)}
        except FalconCredentialError:
            return {"success": False, "error": AUTH_REQUIRED, "code": AUTH_REQUIRED}
        except OAuthReauthRequired as e:
            return {"success": False, "error": str(e)}
        except WebPageAnswer:
            return {"success": False, "error": NOT_A_CONNECTOR, "web_page": True}
        except NotAConnectorAnswer:
            return {"success": False, "error": NOT_A_CONNECTOR}
        except Exception as error:  # noqa: BLE001 - fail closed; the cause is not exposed
            logger.info(
                "mcp_test_connection_failed",
                connector_id=self._connector_log_id(connector),
                error_type=type(error).__name__,
            )
            return {
                "success": False,
                "error": _mcp_request_error_message(error, connector),
            }

    @staticmethod
    def _raise_on_rpc_error(data):
        """Raise ``outbound.RPCError`` when a JSON-RPC answer carries a
        top-level ``error``, whatever the HTTP status was."""
        if isinstance(data, dict) and data.get("error") is not None:
            error = data["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise outbound.RPCError(code)

    @classmethod
    def _tool_call_error_result(cls, connector, tool_name, exc: BaseException):
        logger.error(
            "mcp_tool_call_error",
            connector_id=cls._connector_log_id(connector),
            tool=tool_name,
            error_type=type(exc).__name__,
        )
        return {
            "content": _tool_call_error_content(exc),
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

    @classmethod
    def _oauth_reauth_tool_result(cls, connector, tool_name):
        """The answer to a tool call whose OAuth token could not be refreshed:
        nothing was sent to the server."""
        logger.warning(
            "mcp_tool_call_oauth_reauth_required",
            connector_id=cls._connector_log_id(connector),
            tool=tool_name,
        )
        return {
            "content": (
                f"Error calling {connector.name}.{tool_name}: {OAUTH_SIGN_IN_AGAIN}"
            ),
            "is_error": True,
        }

    async def _async_build_headers(self, connector, *, before_save=None):
        """``_build_headers`` for async callers, under one total deadline.

        An expired OAuth token is refreshed there: a blocking HTTP call and a
        database save, neither of which may run on the event loop (Django
        refuses the save). The work runs in its own thread, so a hanging
        token endpoint stalls no other turn. At the deadline the caller stops
        waiting, but the thread may still finish the refresh later; it writes
        only through a conditional save (after ``before_save``), so it never
        overwrites a newer change. The sync version runs in a worker thread
        instead.
        Raises ``TokenRefreshTimeout`` at the deadline.
        """
        from channels.db import database_sync_to_async

        try:
            return await asyncio.wait_for(
                database_sync_to_async(self._build_headers, thread_sensitive=False)(
                    connector, before_save=before_save
                ),
                timeout=self._background_timeout(self.TOKEN_REFRESH_DEADLINE),
            )
        except TimeoutError as e:
            raise TokenRefreshTimeout(TOKEN_REFRESH_TIMEOUT) from e

    def _build_headers(self, connector, *, before_save=None):
        """Build auth headers for the MCP server."""
        self._check_background()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if connector.auth_type in ("api_key", "bearer"):
            if connector.auth_type == "api_key" and not outbound.header_name_allowed(
                connector.auth_header_name
            ):
                logger.warning("mcp_connector_header_refused", connector=connector.name)
                raise AttemptRefused(HEADER_RESAVE_REQUIRED)
            value = (
                decrypt_token(connector.auth_header_value)
                if decrypt_token is not _DEFAULT_DECRYPT_TOKEN
                else decrypt_falcon_token(connector.auth_header_value)
            )
            if not value:
                raise FalconCredentialError("Connector credential is missing")
            if connector.auth_type == "api_key":
                headers[connector.auth_header_name] = value
            else:
                headers["Authorization"] = f"Bearer {value}"
        elif connector.auth_type == "oauth":
            from ee.falcon_ai.oauth_client import get_valid_access_token

            # Never downgrade a credential failure into an anonymous request.
            try:
                access_token = get_valid_access_token(
                    connector, before_save=before_save
                )
            except (
                ConnectorChanged,
                FalconCredentialError,
                AttemptRefused,
                ConnectorAddressRefused,
                SsrfBlocked,
            ):
                raise
            except Exception as e:  # noqa: BLE001 - fail closed on OAuth refresh
                logger.error(
                    "oauth_header_error",
                    connector_id=self._connector_log_id(connector),
                    error_type=type(e).__name__,
                )
                raise OAuthReauthRequired() from e
            if not access_token:
                logger.error(
                    "oauth_header_error",
                    connector_id=self._connector_log_id(connector),
                    error_type="EmptyAccessToken",
                )
                raise OAuthReauthRequired()
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    _MAX_TOOL_SCHEMA_BYTES = 16_384
    _MAX_CATALOG_BYTES = 262_144

    @staticmethod
    def _validate_payload_items_size(
        items: list[Any], *, label: str, max_bytes: int = 262_144
    ) -> None:
        """Enforce aggregate serialized byte budget across MCP list/read results."""
        total_bytes = len(json.dumps(items, default=str).encode("utf-8"))
        if total_bytes > max_bytes:
            raise ValueError(
                f"MCP {label} payload exceeds maximum aggregate size ({total_bytes} > {max_bytes} bytes)"
            )

    @staticmethod
    def _map_read_error(
        error: BaseException, *, log_event: str, connector
    ) -> dict[str, Any]:
        if isinstance(error, TokenRefreshTimeout):
            logger.warning("mcp_token_refresh_timeout", connector=connector.name)
            return {"success": False, "error": TOKEN_REFRESH_TIMEOUT}
        if isinstance(error, AttemptRefused):
            return {"success": False, "error": str(error)}
        if isinstance(error, FalconCredentialError):
            return {"success": False, "error": AUTH_REQUIRED, "code": AUTH_REQUIRED}
        if isinstance(error, NotAConnectorAnswer):
            logger.error(log_event, error_class=type(error).__name__)
            return {"success": False, "error": NOT_A_CONNECTOR}
        logger.error(
            log_event,
            connector=connector.name,
            error="MCP request failed",
        )
        return {"success": False, "error": _mcp_request_error_message(error, connector)}

    async def list_resources(self, connector):
        """List available resources on an external MCP server."""
        try:
            headers = await self._async_build_headers(connector)
            resources = await self._paged_list_async(
                connector, headers, method="resources/list", result_key="resources"
            )
            return {"success": True, "resources": resources, "count": len(resources)}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_list_resources_error", connector=connector
            )

    def list_resources_sync(self, connector):
        """Synchronous version of ``list_resources``."""
        try:
            headers = self._build_headers(connector)
            resources = self._paged_list_sync(
                connector, headers, method="resources/list", result_key="resources"
            )
            return {"success": True, "resources": resources, "count": len(resources)}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_list_resources_error", connector=connector
            )

    async def list_resource_templates(self, connector):
        """List available resource URI templates on an external MCP server."""
        try:
            headers = await self._async_build_headers(connector)
            templates = await self._paged_list_async(
                connector,
                headers,
                method="resources/templates/list",
                result_key="resourceTemplates",
            )
            return {
                "success": True,
                "resource_templates": templates,
                "count": len(templates),
            }
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error,
                log_event="mcp_list_resource_templates_error",
                connector=connector,
            )

    def list_resource_templates_sync(self, connector):
        """Synchronous version of ``list_resource_templates``."""
        try:
            headers = self._build_headers(connector)
            templates = self._paged_list_sync(
                connector,
                headers,
                method="resources/templates/list",
                result_key="resourceTemplates",
            )
            return {
                "success": True,
                "resource_templates": templates,
                "count": len(templates),
            }
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error,
                log_event="mcp_list_resource_templates_error",
                connector=connector,
            )

    @staticmethod
    def _validate_resource_read_uri(uri: Any) -> str:
        if not isinstance(uri, str) or not uri.strip():
            raise ValueError("Resource URI must be a non-empty string")
        return uri.strip()

    async def read_resource(self, connector, uri):
        """Read a resource by URI from an external MCP server."""
        try:
            clean_uri = self._validate_resource_read_uri(uri)
        except ValueError as err:
            return {"success": False, "error": str(err)}
        try:
            headers = await self._async_build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "resources/read",
                "params": {"uri": clean_uri},
            }
            _url, data = await self._async_post_with_fallback(
                connector,
                payload,
                headers,
                needs="contents",
                allow_fallback_on_ambiguous=False,
            )
            self._raise_on_rpc_error(data)
            result = _result_carrying(data, "contents")
            self._validate_payload_items_size(result["contents"], label="contents")
            return {"success": True, "contents": result["contents"]}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_read_resource_error", connector=connector
            )

    def read_resource_sync(self, connector, uri):
        """Synchronous version of ``read_resource``."""
        try:
            clean_uri = self._validate_resource_read_uri(uri)
        except ValueError as err:
            return {"success": False, "error": str(err)}
        try:
            headers = self._build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "resources/read",
                "params": {"uri": clean_uri},
            }
            _url, data = self._post_with_fallback(
                connector,
                payload,
                headers,
                needs="contents",
                allow_fallback_on_ambiguous=False,
            )
            self._raise_on_rpc_error(data)
            result = _result_carrying(data, "contents")
            self._validate_payload_items_size(result["contents"], label="contents")
            return {"success": True, "contents": result["contents"]}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_read_resource_error", connector=connector
            )

    async def list_prompts(self, connector):
        """List available prompts on an external MCP server."""
        try:
            headers = await self._async_build_headers(connector)
            prompts = await self._paged_list_async(
                connector, headers, method="prompts/list", result_key="prompts"
            )
            return {"success": True, "prompts": prompts, "count": len(prompts)}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_list_prompts_error", connector=connector
            )

    def list_prompts_sync(self, connector):
        """Synchronous version of ``list_prompts``."""
        try:
            headers = self._build_headers(connector)
            prompts = self._paged_list_sync(
                connector, headers, method="prompts/list", result_key="prompts"
            )
            return {"success": True, "prompts": prompts, "count": len(prompts)}
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_list_prompts_error", connector=connector
            )

    @staticmethod
    def _validate_get_prompt_params(
        name: Any, arguments: Any
    ) -> tuple[str, dict[str, Any]]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Prompt name must be a non-empty string")
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("Prompt arguments must be a dictionary")
        return name.strip(), dict(arguments or {})

    async def get_prompt(self, connector, name, arguments=None):
        """Render a prompt by name on an external MCP server."""
        try:
            clean_name, clean_args = self._validate_get_prompt_params(name, arguments)
        except ValueError as err:
            return {"success": False, "error": str(err)}
        try:
            headers = await self._async_build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "prompts/get",
                "params": {"name": clean_name, "arguments": clean_args},
            }
            _url, data = await self._async_post_with_fallback(
                connector,
                payload,
                headers,
                needs="messages",
                allow_fallback_on_ambiguous=False,
            )
            self._raise_on_rpc_error(data)
            result = _result_carrying(data, "messages")
            self._validate_payload_items_size(result["messages"], label="messages")
            return {
                "success": True,
                "description": result.get("description") or "",
                "messages": result["messages"],
            }
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_get_prompt_error", connector=connector
            )

    def get_prompt_sync(self, connector, name, arguments=None):
        """Synchronous version of ``get_prompt``."""
        try:
            clean_name, clean_args = self._validate_get_prompt_params(name, arguments)
        except ValueError as err:
            return {"success": False, "error": str(err)}
        try:
            headers = self._build_headers(connector)
            payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "prompts/get",
                "params": {"name": clean_name, "arguments": clean_args},
            }
            _url, data = self._post_with_fallback(
                connector,
                payload,
                headers,
                needs="messages",
                allow_fallback_on_ambiguous=False,
            )
            self._raise_on_rpc_error(data)
            result = _result_carrying(data, "messages")
            self._validate_payload_items_size(result["messages"], label="messages")
            return {
                "success": True,
                "description": result.get("description") or "",
                "messages": result["messages"],
            }
        except ConnectorChanged:
            return {"success": False, "error": CONNECTOR_CHANGED}
        except Exception as error:  # noqa: BLE001 - fail closed
            return self._map_read_error(
                error, log_event="mcp_get_prompt_error", connector=connector
            )

    @classmethod
    def _validate_discovered_tools_catalog(
        cls, tools: list[Any] | None
    ) -> list[dict[str, Any]]:
        """Enforce per-tool and aggregate serialized catalog size limits."""
        validated: list[dict[str, Any]] = []
        total_bytes = 0
        for tool in tools or []:
            if not isinstance(tool, dict):
                continue
            tool_bytes = len(json.dumps(tool, default=str).encode("utf-8"))
            if tool_bytes > cls._MAX_TOOL_SCHEMA_BYTES:
                tool_name = tool.get("name", "unknown")
                raise ValueError(
                    f"Discovered tool '{tool_name}' exceeds maximum schema size "
                    f"({tool_bytes} > {cls._MAX_TOOL_SCHEMA_BYTES} bytes)"
                )
            total_bytes += tool_bytes
            if total_bytes > cls._MAX_CATALOG_BYTES:
                raise ValueError(
                    f"Discovered tool catalog exceeds maximum aggregate size "
                    f"({total_bytes} > {cls._MAX_CATALOG_BYTES} bytes)"
                )
            validated.append(tool)
        return validated

    def _finish_discovery(self, connector, tools, skipped):
        warning = ""
        if skipped:
            warning = (
                f"{TOOL_WARNING_PREFIX}{self._MAX_TOOL_SCHEMA_BYTES:,} bytes: "
                + ", ".join(skipped[:3])
                + (f" and {len(skipped) - 3} more" if len(skipped) > 3 else "")
            )
        if self._save_discovery(connector, tools, warning) is False:
            return {"success": False, "error": CONNECTOR_CHANGED}
        if warning and not tools:
            return {"success": False, "error": warning}
        result = {"success": True, "tools": tools, "count": len(tools)}
        if warning:
            result["discovery_warning"] = warning
        return result

    def _save_discovery(self, connector, tools, warning=""):
        """Save discovered tools to the connector model."""
        tools = self._validate_discovered_tools_catalog(tools)
        return save_connector(
            connector,
            {
                "discovered_tools": tools,
                "enabled_tool_names": [t.get("name", "") for t in tools],
                "is_verified": bool(tools) or not warning,
                "last_discovery_at": timezone.now(),
                "last_error": warning,
            },
        )

    def _save_error(self, connector, error):
        """Save error to the connector model."""
        save_connector(
            connector,
            {"last_error": error[:500], "is_verified": False},
            discard_stale=True,
        )
