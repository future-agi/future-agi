"""HTTP relay pieces shared by every Platform route that forwards into a managed sandbox.

A relay resolves the sandbox through the provider on every request, mints a preview URL
for one port, and forwards with the provider's own headers, which never reach the caller.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import requests
import urllib3
from django.http.request import RawPostDataException

from simulate.services import hosted_sandbox
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_sandbox import SandboxPreview

MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
INBOUND_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "x-api-secret",
    }
)
RESPONSE_HEADERS_TO_SKIP = HOP_BY_HOP_HEADERS | {
    "content-length",
    "content-encoding",
    "set-cookie",
    "content-security-policy",
    "x-content-type-options",
    "content-disposition",
}


class RelayDeadlineExceededError(Exception):
    """Raised when an upstream sandbox relay call exceeds its whole-call time budget."""


class RelayResponseTooLargeError(Exception):
    """Raised when an upstream sandbox reply exceeds MAX_RESPONSE_BYTES."""


def target_url(base_url: str, target_path: str, query_string: str) -> str:
    if "\x00" in target_path or target_path.startswith("//"):
        raise HostedHarnessError(
            "ingress_path_invalid",
            "the hosted callback path is invalid",
            status_code=400,
        )
    encoded_path = quote(target_path.lstrip("/"), safe="/%:@-._~!$&'()*+,;=")
    url = f"{base_url.rstrip('/')}/{encoded_path}"
    return f"{url}?{query_string}" if query_string else url


def request_body(request) -> bytes:
    try:
        body: bytes = request.body
        return body
    except RawPostDataException:
        return json.dumps(
            request.data,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")


def sandbox_preview(
    provider_ref: str, port: int, *, expires_in_seconds: int
) -> SandboxPreview:
    """The provider's preview URL for one port of a live sandbox, always HTTPS."""
    provider = hosted_sandbox.get_sandbox_provider()
    sandbox = provider.get(provider_ref, request_timeout=30)
    preview = provider.create_preview_url(
        sandbox, port, expires_in_seconds=expires_in_seconds
    )
    if not preview.url.startswith("https://"):
        raise ValueError("sandbox callback target is not HTTPS")
    return preview


def _declared_content_length(upstream: Any) -> int:
    headers = getattr(upstream, "headers", None)
    if not headers:
        return 0
    try:
        return int(headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return 0


def _set_raw_socket_timeout(upstream: Any, remaining: float) -> None:
    raw = getattr(upstream, "raw", None)
    if raw is None:
        return
    conn = getattr(raw, "_connection", None)
    sock = getattr(conn, "sock", None)
    if sock is None:
        fp = getattr(raw, "_fp", None)
        sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        with contextlib.suppress(OSError):
            sock.settimeout(max(0.001, remaining))


@contextlib.contextmanager
def relay_deadline_guard(
    http: requests.Session,
    deadline: float,
    *,
    clock: Callable[[], float] = time.monotonic,
):
    """Enforce one monotonic whole-call deadline across connect, TLS, headers, and body
    by shutting down any active connection socket the moment ``deadline`` expires."""
    remaining = deadline - clock()
    if remaining <= 0:
        raise RelayDeadlineExceededError("upstream response timed out")
    aborted = threading.Event()
    lock = threading.Lock()
    conns: list[Any] = []
    restores: list[tuple[Any, str, Any]] = []

    def _abort() -> None:
        aborted.set()
        with lock:
            snapshot = list(conns)
        for conn in snapshot:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    sock.close()

    wrapped_pools: set[int] = set()

    def _wrap_pool(pool: Any) -> Any:
        if id(pool) in wrapped_pools:
            return pool
        wrapped_pools.add(id(pool))
        orig_get_conn = pool._get_conn

        def _tracked_get_conn(timeout: Any = None) -> Any:
            if aborted.is_set():
                raise RelayDeadlineExceededError("upstream response timed out")
            conn = orig_get_conn(timeout=timeout)
            with lock:
                conns.append(conn)
            if aborted.is_set():
                _abort()
                raise RelayDeadlineExceededError("upstream response timed out")
            return conn

        pool._get_conn = _tracked_get_conn
        restores.append((pool, "_get_conn", orig_get_conn))
        return pool

    for adapter in http.adapters.values():
        if hasattr(adapter, "get_connection_with_tls_context"):
            orig_get_pool = adapter.get_connection_with_tls_context

            def _tracked_get_pool(
                *args: Any, _orig: Any = orig_get_pool, **kwargs: Any
            ) -> Any:
                return _wrap_pool(_orig(*args, **kwargs))

            adapter.get_connection_with_tls_context = _tracked_get_pool
            restores.append((adapter, "get_connection_with_tls_context", orig_get_pool))

    timer = threading.Timer(remaining, _abort)
    timer.daemon = True
    timer.start()
    try:
        yield aborted
    finally:
        timer.cancel()
        for obj, attr, orig in reversed(restores):
            setattr(obj, attr, orig)


def read_bounded_response(
    upstream: Any,
    *,
    method: str,
    max_bytes: int,
    deadline: float,
    aborted: threading.Event | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bytes:
    """Stream an upstream response while enforcing both ``max_bytes`` and a hard
    whole-call ``deadline`` on every socket read."""
    status_code = getattr(upstream, "status_code", None)
    if (
        method.upper() != "HEAD"
        and status_code not in (204, 304)
        and _declared_content_length(upstream) > max_bytes
    ):
        raise RelayResponseTooLargeError("upstream response is too large")

    if (aborted is not None and aborted.is_set()) or clock() >= deadline:
        raise RelayDeadlineExceededError("upstream response timed out")

    raw = getattr(upstream, "raw", None)
    if isinstance(raw, urllib3.response.HTTPResponse) and callable(
        getattr(raw, "read1", None)
    ):
        chunks: list[bytes] = []
        received = 0
        while True:
            remaining = deadline - clock()
            if remaining <= 0 or (aborted is not None and aborted.is_set()):
                raise RelayDeadlineExceededError("upstream response timed out")
            _set_raw_socket_timeout(upstream, remaining)
            read_size = min(READ_CHUNK_BYTES, max_bytes + 1 - received)
            try:
                chunk = raw.read1(read_size, decode_content=True)
            except (
                requests.RequestException,
                urllib3.exceptions.HTTPError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
            ) as exc:
                if (aborted is not None and aborted.is_set()) or clock() >= deadline:
                    raise RelayDeadlineExceededError(
                        "upstream response timed out"
                    ) from exc
                raise
            if (aborted is not None and aborted.is_set()) or clock() >= deadline:
                raise RelayDeadlineExceededError("upstream response timed out")
            if not chunk:
                break
            received += len(chunk)
            if received > max_bytes:
                raise RelayResponseTooLargeError("upstream response is too large")
            chunks.append(chunk)
        return b"".join(chunks)

    iter_content = getattr(upstream, "iter_content", None)
    if callable(iter_content):
        chunks = []
        received = 0
        for chunk in iter_content(chunk_size=READ_CHUNK_BYTES):
            if not chunk:
                continue
            received += len(chunk)
            if received > max_bytes:
                raise RelayResponseTooLargeError("upstream response is too large")
            if (aborted is not None and aborted.is_set()) or clock() > deadline:
                raise RelayDeadlineExceededError("upstream response timed out")
            chunks.append(chunk)
        return b"".join(chunks)

    content: bytes = upstream.content
    if len(content) > max_bytes:
        raise RelayResponseTooLargeError("upstream response is too large")
    if (aborted is not None and aborted.is_set()) or clock() > deadline:
        raise RelayDeadlineExceededError("upstream response timed out")
    return content


def _is_json_content_type(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def apply_relayed_response_headers(response: Any, upstream_headers: Any) -> None:
    """Copy allowed upstream headers onto ``response`` and apply safe defaults."""
    for name, value in upstream_headers.items():
        if name.lower() not in RESPONSE_HEADERS_TO_SKIP:
            response[name] = value
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox; default-src 'none'"
    content_type = str(response.get("Content-Type") or "")
    if not _is_json_content_type(content_type):
        response["Content-Disposition"] = "attachment"
