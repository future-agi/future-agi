import itertools
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
import requests
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from simulate.models import HostedHarnessAttempt
from simulate.services import hosted_harness_ingress as ingress
from simulate.services import hosted_sandbox
from simulate.views.hosted_harness import HostedHarnessIngressProxyView


class _StreamedUpstream:
    """A streamed upstream reply that counts the bytes the relay pulls from it."""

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


def _endless(chunk, total):
    """Yield ``chunk`` until ``total`` bytes have gone out, built lazily."""
    for _ in range(total // len(chunk)):
        yield chunk


@pytest.fixture
def active_callback(settings, monkeypatch):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.invalid"
    attempt = HostedHarnessAttempt(
        id=uuid4(),
        provider_ref="local-fixture",
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    url = ingress.create_ingress_proxy_url(None, attempt, 8080, expires_in_seconds=300)
    token = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[1])
    monkeypatch.setattr(
        HostedHarnessAttempt.no_workspace_objects, "get", Mock(return_value=attempt)
    )
    provider = Mock()
    provider.create_preview_url.return_value = SimpleNamespace(
        url="https://sandbox.invalid", headers={}
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    relay = Mock(return_value=_StreamedUpstream([b"OK"]))
    monkeypatch.setattr(ingress.requests, "request", relay)
    return token, relay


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
    token, relay = active_callback
    request = APIRequestFactory().generic(method, "/", payload, content_type)
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 200
    assert relay.call_args.kwargs["data"] == payload
    assert relay.call_args.kwargs["headers"]["Content-Type"] == content_type


def test_callback_bounds_read_before_relay(active_callback, monkeypatch):
    token, relay = active_callback
    monkeypatch.setattr(ingress, "MAX_REQUEST_BYTES", 3)
    request = APIRequestFactory().generic("POST", "/", "12345678", "text/plain")
    read = Mock(wraps=request.read)
    monkeypatch.setattr(request, "read", read)
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 413
    for call in read.call_args_list:
        assert call.args and 0 <= call.args[0] <= 4
    relay.assert_not_called()


def _post(token):
    request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
    return HostedHarnessIngressProxyView.as_view()(request, token=token)


def test_callback_relays_streamed_reply_and_closes_upstream(active_callback):
    token, relay = active_callback
    upstream = _StreamedUpstream(
        [b"he", b"llo"], status_code=201, headers={"Content-Type": "text/plain"}
    )
    relay.return_value = upstream
    response = _post(token)
    assert response.status_code == 201
    assert response.content == b"hello"
    assert response["Content-Type"] == "text/plain"
    assert relay.call_args.kwargs["stream"] is True
    assert upstream.closed


def test_callback_stops_reading_oversized_reply_at_cap(active_callback):
    token, relay = active_callback
    chunk = b"x" * (64 * 1024)
    upstream = _StreamedUpstream(_endless(chunk, 64 * 1024 * 1024))
    relay.return_value = upstream
    response = _post(token)
    assert response.status_code == 502
    assert relay.call_args.kwargs["stream"] is True
    assert upstream.consumed <= ingress.MAX_RESPONSE_BYTES + len(chunk)
    assert upstream.closed


def test_callback_rejects_declared_oversized_reply_without_reading(active_callback):
    token, relay = active_callback
    upstream = _StreamedUpstream(
        _endless(b"x" * 1024, 64 * 1024 * 1024),
        headers={"Content-Length": str(ingress.MAX_RESPONSE_BYTES + 1)},
    )
    relay.return_value = upstream
    response = _post(token)
    assert response.status_code == 502
    assert upstream.consumed == 0
    assert upstream.closed


def test_callback_head_reply_is_not_judged_by_declared_length(active_callback):
    token, relay = active_callback
    upstream = _StreamedUpstream(
        [], headers={"Content-Length": str(ingress.MAX_RESPONSE_BYTES + 1)}
    )
    relay.return_value = upstream
    request = APIRequestFactory().generic("HEAD", "/")
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 200
    assert upstream.closed


def test_callback_ignores_unparseable_content_length(active_callback):
    token, relay = active_callback
    upstream = _StreamedUpstream([b"OK"], headers={"Content-Length": "not-a-number"})
    relay.return_value = upstream
    response = _post(token)
    assert response.status_code == 200
    assert response.content == b"OK"
    assert upstream.closed


def test_callback_stops_slow_reply_at_overall_deadline(active_callback, monkeypatch):
    token, relay = active_callback
    # Each clock read moves 100 s on, so the first chunk lands past the deadline.
    ticks = itertools.count(0.0, 100.0)
    monkeypatch.setattr(ingress, "monotonic", lambda: next(ticks))
    upstream = _StreamedUpstream(_endless(b"x", 1024 * 1024))
    relay.return_value = upstream
    response = _post(token)
    assert response.status_code == 504
    assert upstream.consumed == 1
    assert upstream.closed


def test_callback_mid_stream_failure_is_typed_502(active_callback):
    token, relay = active_callback

    def broken():
        yield b"partial"
        raise requests.exceptions.ChunkedEncodingError("connection reset")

    upstream = _StreamedUpstream(broken())
    relay.return_value = upstream
    response = _post(token)
    assert response.status_code == 502
    assert response.data["error"] == "ingress_unavailable"
    assert upstream.closed
