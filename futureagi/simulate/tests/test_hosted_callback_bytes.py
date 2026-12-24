from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import hosted_harness_ingress as ingress
from simulate.services import hosted_sandbox
from simulate.views.hosted_harness import HostedHarnessIngressProxyView


@pytest.fixture
def active_callback(settings, monkeypatch):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.invalid"
    attempt = HostedHarnessAttempt(
        id=uuid4(),
        attempt_number=1,
        provider_ref="local-fixture",
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    attempt.job = HostedHarnessJob(
        id=uuid4(), current_attempt_number=1, credentials_revoked_through=0
    )
    url = ingress.create_ingress_proxy_url(None, attempt, 8080, expires_in_seconds=300)
    token = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[1])
    # The callback reads the attempt and its job from the primary in one query.
    attempts = Mock()
    attempts.using.return_value.select_related.return_value.get.return_value = attempt
    monkeypatch.setattr(HostedHarnessAttempt, "no_workspace_objects", attempts)
    provider = Mock()
    provider.create_preview_url.return_value = SimpleNamespace(
        url="https://sandbox.invalid", headers={}
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    relay = Mock(
        return_value=SimpleNamespace(status_code=200, content=b"OK", headers={})
    )
    monkeypatch.setattr(ingress.requests, "request", relay)
    return token, relay, attempt


@pytest.mark.parametrize(
    ("method", "content_type", "payload"),
    [
        ("POST", "application/x-www-form-urlencoded", b"name=a+b&name=a%20b"),
        ("PUT", "application/json; charset=utf-8", b'{ "message" : "hello" }\n'),
        ("PATCH", "application/octet-stream", b"\x00\xff"),
    ],
)
def test_callback_forwards_original_bytes(
    active_callback, method, content_type, payload
):
    token, relay, _attempt = active_callback
    request = APIRequestFactory().generic(method, "/", payload, content_type)
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 200
    assert relay.call_args.kwargs["data"] == payload
    assert relay.call_args.kwargs["headers"]["Content-Type"] == content_type


def test_callback_bounds_read_before_relay(active_callback, monkeypatch):
    token, relay, _attempt = active_callback
    monkeypatch.setattr(ingress, "MAX_REQUEST_BYTES", 3)
    request = APIRequestFactory().generic("POST", "/", "12345678", "text/plain")
    read = Mock(wraps=request.read)
    monkeypatch.setattr(request, "read", read)
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 413
    for call in read.call_args_list:
        assert call.args and 0 <= call.args[0] <= 4
    relay.assert_not_called()


class _StreamedUpstream:
    """Streamed upstream test double that tracks consumed bytes and close state."""

    def __init__(self, chunks, *, status_code=200, headers=None):
        self._chunks = chunks
        self.status_code = status_code
        self.headers = headers or {}
        self.consumed = 0
        self.closed = False

    def iter_content(self, chunk_size=None):
        for chunk in self._chunks:
            self.consumed += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


def _make_active_token(settings, monkeypatch, preview_url: str):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.invalid"
    attempt = HostedHarnessAttempt(
        id=uuid4(),
        attempt_number=1,
        provider_ref="local-fixture",
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    attempt.job = HostedHarnessJob(
        id=uuid4(), current_attempt_number=1, credentials_revoked_through=0
    )
    url = ingress.create_ingress_proxy_url(None, attempt, 8080, expires_in_seconds=300)
    token = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[1])
    attempts = Mock()
    attempts.using.return_value.select_related.return_value.get.return_value = attempt
    monkeypatch.setattr(HostedHarnessAttempt, "no_workspace_objects", attempts)
    monkeypatch.setattr(
        ingress,
        "sandbox_preview",
        Mock(return_value=SimpleNamespace(url=preview_url, headers={})),
    )
    return token


@pytest.mark.parametrize("closed_by", ["cutoff", "later_attempt"])
def test_callback_from_a_displaced_attempt_is_closed(active_callback, closed_by):
    token, relay, attempt = active_callback
    if closed_by == "cutoff":
        attempt.job.credentials_revoked_through = attempt.attempt_number
    else:
        attempt.job.current_attempt_number = attempt.attempt_number + 1
    request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 410
    relay.assert_not_called()


def test_callback_stops_slow_drip_reply_at_whole_call_deadline(settings, monkeypatch):
    import socket
    import threading
    import time

    stop = threading.Event()
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(4)
    port = server_sock.getsockname()[1]

    def _serve():
        server_sock.settimeout(2.0)
        try:
            conn, _ = server_sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(2.0)
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: 80\r\n"
                    b"Connection: close\r\n\r\n"
                )
                for _ in range(80):
                    if stop.is_set():
                        break
                    conn.sendall(b"x")
                    time.sleep(0.025)
            except OSError:
                return

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        token = _make_active_token(settings, monkeypatch, f"http://127.0.0.1:{port}")
        monkeypatch.setattr(ingress, "_RELAY_TIMEOUT", (5.0, 5.0))
        monkeypatch.setattr(ingress, "_RELAY_DEADLINE_SECONDS", 0.25, raising=False)
        request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
        started = time.monotonic()
        response = HostedHarnessIngressProxyView.as_view()(request, token=token)
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        server_sock.close()
        thread.join(timeout=2.0)

    assert response.status_code == 504
    assert elapsed < 1.0, f"relay held call for {elapsed:.2f}s past 0.25s budget"


def test_callback_stops_slow_drip_headers_at_whole_call_deadline(settings, monkeypatch):
    import socket
    import threading
    import time

    stop = threading.Event()
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(4)
    port = server_sock.getsockname()[1]

    def _serve():
        server_sock.settimeout(2.0)
        try:
            conn, _ = server_sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(2.0)
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                for idx in range(60):
                    if stop.is_set():
                        break
                    conn.sendall(f"X-Drip-{idx}: a\r\n".encode("ascii"))
                    time.sleep(0.03)
                if not stop.is_set():
                    conn.sendall(b"Content-Length: 0\r\n\r\n")
            except OSError:
                return

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        token = _make_active_token(settings, monkeypatch, f"http://127.0.0.1:{port}")
        monkeypatch.setattr(ingress, "_RELAY_TIMEOUT", (5.0, 5.0))
        monkeypatch.setattr(ingress, "_RELAY_DEADLINE_SECONDS", 0.25, raising=False)
        request = APIRequestFactory().generic("GET", "/", b"", "text/plain")
        started = time.monotonic()
        response = HostedHarnessIngressProxyView.as_view()(request, token=token)
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        server_sock.close()
        thread.join(timeout=2.0)

    assert response.status_code == 504
    assert elapsed < 1.0, f"relay held header drip for {elapsed:.2f}s past 0.25s budget"


def test_callback_streams_oversized_reply_and_stops_at_cap(
    active_callback, monkeypatch
):
    token, relay, _attempt = active_callback
    monkeypatch.setattr(ingress, "MAX_RESPONSE_BYTES", 1024)
    chunk = b"a" * 256
    upstream = _StreamedUpstream(chunk for _ in range(100))
    relay.return_value = upstream

    request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)

    assert response.status_code == 502
    assert relay.call_args.kwargs["stream"] is True
    assert upstream.consumed <= 1024 + 256
    assert upstream.closed is True


def test_callback_rejects_declared_oversized_reply_without_reading(
    active_callback, monkeypatch
):
    token, relay, _attempt = active_callback
    monkeypatch.setattr(ingress, "MAX_RESPONSE_BYTES", 1024)
    upstream = _StreamedUpstream([b"data"], headers={"Content-Length": "4096"})
    relay.return_value = upstream

    request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)

    assert response.status_code == 502
    assert upstream.consumed == 0
    assert upstream.closed is True


@pytest.mark.parametrize(
    ("method", "status_code", "headers"),
    [
        ("HEAD", 200, {"Content-Length": "99999999"}),
        ("GET", 204, {"Content-Length": "99999999"}),
        ("GET", 200, {"Content-Length": "not-a-number"}),
    ],
)
def test_callback_exempts_bodyless_and_unparseable_content_length(
    active_callback, monkeypatch, method, status_code, headers
):
    token, relay, _attempt = active_callback
    monkeypatch.setattr(ingress, "MAX_RESPONSE_BYTES", 1024)
    chunks = [b"ok"] if status_code == 200 and method == "GET" else []
    upstream = _StreamedUpstream(chunks, status_code=status_code, headers=headers)
    relay.return_value = upstream

    request = APIRequestFactory().generic(method, "/", b"", "text/plain")
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)

    assert response.status_code == status_code
    assert upstream.closed is True


def test_callback_relays_real_http_reply_within_deadline(settings, monkeypatch):
    import socket
    import threading

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(4)
    port = server_sock.getsockname()[1]

    def _serve():
        server_sock.settimeout(2.0)
        try:
            conn, _ = server_sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(2.0)
            try:
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 201 Created\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"X-Relay-Check: passed\r\n"
                    b"Content-Length: 5\r\n"
                    b"Connection: close\r\n\r\n"
                    b"hello"
                )
            except OSError:
                return

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        token = _make_active_token(settings, monkeypatch, f"http://127.0.0.1:{port}")
        monkeypatch.setattr(ingress, "_RELAY_DEADLINE_SECONDS", 5.0, raising=False)
        request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
        response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    finally:
        server_sock.close()
        thread.join(timeout=2.0)

    assert response.status_code == 201
    assert response.content == b"hello"
    assert response["X-Relay-Check"] == "passed"


def _rl_session():
    return SimpleNamespace(
        id=uuid4(),
        provider_ref="local-fixture",
        sandbox_session_id="sbx-session",
        bearer=lambda: "sandbox-bearer",
    )


def test_rl_relay_buffered_stops_64mib_stream_at_cap(monkeypatch):
    from simulate.services import rl_sessions
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.sandbox_relay import MAX_RESPONSE_BYTES, READ_CHUNK_BYTES

    chunk = b"a" * READ_CHUNK_BYTES
    total_chunks = (64 * 1024 * 1024) // READ_CHUNK_BYTES
    upstream = _StreamedUpstream(chunk for _ in range(total_chunks))
    relay = Mock(return_value=upstream)
    monkeypatch.setattr(rl_sessions.requests, "request", relay)
    monkeypatch.setattr(
        rl_sessions,
        "_preview",
        Mock(return_value=SimpleNamespace(url="https://sandbox.invalid", headers={})),
    )

    with pytest.raises(HostedHarnessError) as raised:
        rl_sessions.relay_buffered(_rl_session(), "POST", "env/session", b"{}")

    assert raised.value.code == "response_too_large"
    assert raised.value.status_code == 502
    assert relay.call_args.kwargs["stream"] is True
    assert upstream.consumed <= MAX_RESPONSE_BYTES + READ_CHUNK_BYTES
    assert upstream.closed is True


def test_rl_relay_buffered_keeps_inspected_error_bytes(monkeypatch):
    from simulate.services import rl_sessions

    payload = b'{"detail": "busy"}'
    upstream = _StreamedUpstream(
        [payload],
        status_code=503,
        headers={"Content-Type": "application/json", "X-ORS-Server": "other"},
    )
    upstream._content_consumed = False
    monkeypatch.setattr(rl_sessions.requests, "request", Mock(return_value=upstream))
    monkeypatch.setattr(
        rl_sessions,
        "_preview",
        Mock(return_value=SimpleNamespace(url="https://sandbox.invalid", headers={})),
    )
    monkeypatch.setattr(rl_sessions, "_sandbox_gone", Mock(return_value=False))

    status, content, _ = rl_sessions.relay_buffered(
        _rl_session(), "POST", "env/session", b"{}"
    )

    assert status == 503
    assert content == payload
    assert upstream.closed is True


def test_rl_tools_fetch_stops_oversized_stream_at_cap(monkeypatch):
    from simulate.services import rl_sessions
    from simulate.services.sandbox_relay import MAX_RESPONSE_BYTES, READ_CHUNK_BYTES

    chunk = b"a" * READ_CHUNK_BYTES
    total_chunks = (64 * 1024 * 1024) // READ_CHUNK_BYTES
    upstream = _StreamedUpstream(chunk for _ in range(total_chunks))
    fetch = Mock(return_value=upstream)
    monkeypatch.setattr(rl_sessions.requests, "get", fetch)

    preview = SimpleNamespace(url="https://sandbox.invalid", headers={})
    assert rl_sessions._fetch_sandbox_tools("env", preview, "tok", "ors") is None
    assert fetch.call_args.kwargs["stream"] is True
    assert upstream.consumed <= MAX_RESPONSE_BYTES + READ_CHUNK_BYTES
    assert upstream.closed is True
