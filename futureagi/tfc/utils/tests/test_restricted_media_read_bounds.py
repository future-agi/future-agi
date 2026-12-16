"""Tests bounding storage-endpoint DNS lookups and own-storage media read time."""

from __future__ import annotations

import socket
import threading
from unittest.mock import MagicMock, patch

import pytest

from model_serving.app.utils import outbound_guard
from tfc.utils import storage


def test_storage_endpoint_lookup_fails_closed_when_direct_call_times_out(monkeypatch):
    gate = threading.Event()

    def hanging_getaddrinfo(host, port):
        gate.wait(timeout=5.0)
        return []

    monkeypatch.setattr(
        outbound_guard,
        "_own_endpoints",
        lambda: [("minio.internal", frozenset({("http", 9000)}))],
    )
    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", hanging_getaddrinfo)
    monkeypatch.setattr(outbound_guard, "_DEFAULT_TIMEOUT_SECONDS", 0.05)

    try:
        assert outbound_guard.storage_endpoint_address("203.0.113.10", 9000) is True
        assert outbound_guard.storage_endpoint_address("203.0.113.10", 8443) is False
    finally:
        gate.set()


def test_storage_endpoint_lookup_respects_caller_deadline(monkeypatch):
    gate = threading.Event()

    def hanging_getaddrinfo(host, port):
        gate.wait(timeout=5.0)
        return []

    monkeypatch.setattr(
        outbound_guard,
        "_own_endpoints",
        lambda: [("minio.internal", frozenset({("http", 9000)}))],
    )
    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", hanging_getaddrinfo)

    try:
        with pytest.raises(TimeoutError):
            outbound_guard._storage_endpoint_addresses(
                deadline=outbound_guard._monotonic() + 0.05
            )
    finally:
        gate.set()


def test_refusing_resolves_storage_endpoints_once_per_hop(monkeypatch):
    calls = 0

    def fake_getaddrinfo(host, port):
        nonlocal calls
        calls += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.50", 0))]

    monkeypatch.setattr(
        outbound_guard,
        "_own_endpoints",
        lambda: [("minio.internal", frozenset({("http", 9000)}))],
    )
    monkeypatch.setattr(outbound_guard.socket, "getaddrinfo", fake_getaddrinfo)

    refused = outbound_guard._refusing(
        outbound_guard.storage_endpoint_address,
        9000,
        outbound_guard._monotonic() + 5.0,
    )
    assert refused is not None
    assert refused("203.0.113.50") is True
    assert refused("203.0.113.51") is False
    assert calls == 1


def test_read_own_storage_object_enforces_total_read_time_budget(monkeypatch):
    now = [100.0]

    def fake_monotonic():
        return now[0]

    class TrickleResponse:
        def __init__(self) -> None:
            self.closed = False
            self.released = False
            self.reads = 0

        def read(self, size: int = 8192) -> bytes:
            self.reads += 1
            now[0] += 0.6
            return b"x" * 16

        def close(self) -> None:
            self.closed = True

        def release_conn(self) -> None:
            self.released = True

    resp = TrickleResponse()
    client = MagicMock()
    client.get_object.return_value = resp

    monkeypatch.setattr(storage.time, "monotonic", fake_monotonic)
    with (
        patch.object(storage, "is_own_storage_url", return_value=True),
        patch.object(storage, "extract_object_key", return_value="org-1/audio.wav"),
        patch.object(storage, "_verify_own_storage_key_owner"),
        patch.object(storage, "get_storage_client", return_value=client),
    ):
        with pytest.raises(TimeoutError, match="time budget exceeded"):
            storage._read_own_storage_object(
                "https://minio.internal/uploads/org-1/audio.wav",
                "uploads",
                organization_id="org-1",
                total_timeout=1.0,
            )

    assert resp.closed is True
    assert resp.released is True
    assert resp.reads == 2
