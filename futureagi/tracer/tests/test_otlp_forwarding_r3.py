"""OTLP forwarding r3: the test-ping deadline covers the TLS handshake and DNS."""

import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services import otlp_forwarding as svc


def test_blocking_tls_handshake_hits_total_deadline():
    client_end, server_end = socket.socketpair()
    stop = threading.Event()

    def stall_handshake():
        # A TLS record header announcing a 16 KiB handshake record, then one
        # byte at a time: each recv succeeds well inside the per-recv timeout.
        server_end.settimeout(5)
        try:
            server_end.recv(65536)  # ClientHello
            # ...whose first message is a ServerHello of matching length.
            server_end.sendall(b"\x16\x03\x03\x40\x00" + b"\x02\x00\x3f\xfc")
            for _ in range(15):
                if stop.is_set():
                    return
                server_end.sendall(b"\x03")
                time.sleep(0.3)
        except OSError:
            pass

    t = threading.Thread(target=stall_handshake, daemon=True)
    t.start()

    def fake_create_connection(address, timeout=None, *args, **kwargs):
        # CPython bounds one do_handshake() call by the socket timeout; use a
        # per-op timeout longer than the total budget so only abort() can end it.
        client_end.settimeout(10)
        return client_end

    start = time.monotonic()
    with patch.object(svc.socket, "create_connection", fake_create_connection):
        with pytest.raises(TimeoutError):
            svc._http_post(
                url="https://otel.customer.example/v1/traces",
                ip="93.184.216.34",
                headers={},
                body=b"{}",
                timeout=1.0,
            )
    stop.set()
    elapsed = time.monotonic() - start
    server_end.close()
    assert elapsed < 2.5, f"handshake outlived the deadline ({elapsed:.1f}s)"


def test_dns_resolution_runs_inside_the_deadline():
    def slow_getaddrinfo(host, port, *args, **kwargs):
        time.sleep(3)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    config = SimpleNamespace(
        endpoint_url="https://otel.customer.example/v1/traces",
        headers_encrypted=None,
    )
    start = time.monotonic()
    with (
        patch.object(svc, "TEST_TIMEOUT_SECONDS", 0.5),
        patch.object(svc.socket, "getaddrinfo", slow_getaddrinfo),
        patch.object(svc, "_http_post", return_value=200),
    ):
        result = svc.send_test_span(config)
    elapsed = time.monotonic() - start
    assert elapsed < 1.5, f"DNS outlived the deadline ({elapsed:.1f}s)"
    assert result["ok"] is False


def test_validation_without_deadline_still_resolves():
    def fast(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    with patch.object(svc.socket, "getaddrinfo", fast):
        assert svc.resolve_public_addresses("https://otel.customer.example/x") == (
            "otel.customer.example",
            443,
            ["93.184.216.34"],
        )
