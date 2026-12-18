"""Regression tests for cached sandbox preview routing and bounded ingress streaming."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
import requests
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from simulate.models import HostedHarnessAttempt
from simulate.services import hosted_harness_ingress as ingress
from simulate.services import hosted_sandbox, sandbox_relay
from simulate.services.hosted_sandbox import SandboxPreview
from simulate.views.hosted_harness import HostedHarnessIngressProxyView


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _make_attempt_and_token(
    settings, monkeypatch, *, provider_ref: str = "sbx-cache-1", port: int = 8080
):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.invalid"
    attempt = HostedHarnessAttempt(
        id=uuid4(),
        provider_ref=provider_ref,
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    url = ingress.create_ingress_proxy_url(None, attempt, port, expires_in_seconds=600)
    token = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[1])
    monkeypatch.setattr(
        HostedHarnessAttempt.no_workspace_objects, "get", Mock(return_value=attempt)
    )
    return attempt, token


def test_ingress_caches_sandbox_preview_across_requests(settings, monkeypatch):
    _attempt, token = _make_attempt_and_token(settings, monkeypatch)
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-cache-1")
    provider.create_preview_url.return_value = SandboxPreview(
        url="https://sandbox.invalid",
        headers={"e2b-traffic-access-token": "tok-1"},
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    relay = Mock(
        return_value=SimpleNamespace(status_code=200, content=b"OK", headers={})
    )
    monkeypatch.setattr(ingress.requests, "request", relay)

    for _ in range(3):
        request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
        response = HostedHarnessIngressProxyView.as_view()(request, token=token)
        assert response.status_code == 200

    assert provider.get.call_count == 1
    assert provider.create_preview_url.call_count == 1
    assert relay.call_count == 3
    for call in relay.call_args_list:
        assert call.kwargs["headers"]["e2b-traffic-access-token"] == "tok-1"


def test_ingress_cache_is_scoped_per_attempt_and_port(settings, monkeypatch):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.invalid"
    attempt_a = HostedHarnessAttempt(
        id=uuid4(),
        provider_ref="sbx-shared-ref",
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    attempt_b = HostedHarnessAttempt(
        id=uuid4(),
        provider_ref="sbx-shared-ref",
        expires_at=timezone.now() + timedelta(minutes=10),
    )
    attempts = {attempt_a.id: attempt_a, attempt_b.id: attempt_b}
    monkeypatch.setattr(
        HostedHarnessAttempt.no_workspace_objects,
        "get",
        lambda id: attempts[id],
    )

    url_a = ingress.create_ingress_proxy_url(
        None, attempt_a, 8080, expires_in_seconds=600
    )
    url_b = ingress.create_ingress_proxy_url(
        None, attempt_b, 8080, expires_in_seconds=600
    )
    token_a = unquote(urlsplit(url_a).path.rstrip("/").rsplit("/", 1)[1])
    token_b = unquote(urlsplit(url_b).path.rstrip("/").rsplit("/", 1)[1])

    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-shared-ref")
    provider.create_preview_url.side_effect = [
        SandboxPreview(url="https://a.invalid", headers={"X-Tok": "a"}),
        SandboxPreview(url="https://b.invalid", headers={"X-Tok": "b"}),
    ]
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    relay = Mock(
        return_value=SimpleNamespace(status_code=200, content=b"OK", headers={})
    )
    monkeypatch.setattr(ingress.requests, "request", relay)

    resp_a = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token_a,
    )
    resp_b = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token_b,
    )
    assert resp_a.status_code == 200
    assert resp_b.status_code == 200
    assert provider.get.call_count == 2
    assert relay.call_args_list[0].kwargs["headers"]["X-Tok"] == "a"
    assert relay.call_args_list[1].kwargs["headers"]["X-Tok"] == "b"


@pytest.mark.parametrize("stale_status", [401, 403, 502])
def test_ingress_invalidates_and_retries_once_on_stale_cached_preview(
    settings, monkeypatch, stale_status
):
    _attempt, token = _make_attempt_and_token(
        settings, monkeypatch, provider_ref=f"sbx-stale-{stale_status}"
    )
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id=f"sbx-stale-{stale_status}")
    provider.create_preview_url.side_effect = [
        SandboxPreview(
            url="https://sandbox.invalid",
            headers={"e2b-traffic-access-token": "tok-old"},
        ),
        SandboxPreview(
            url="https://sandbox.invalid",
            headers={"e2b-traffic-access-token": "tok-new"},
        ),
    ]
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )

    def _fake_relay(method, url, *, headers, **kwargs):
        if (
            headers.get("e2b-traffic-access-token") == "tok-old"
            and relay.call_count >= 2
        ):
            return SimpleNamespace(
                status_code=stale_status, content=b"stale", headers={}
            )
        return SimpleNamespace(status_code=200, content=b"OK", headers={})

    relay = Mock(side_effect=_fake_relay)
    monkeypatch.setattr(ingress.requests, "request", relay)

    # Request 1 populates cache with tok-old.
    r1 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r1.status_code == 200
    assert provider.get.call_count == 1

    # Request 2 hits cache (stale_status), refreshes to tok-new, and retries -> 200.
    r2 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r2.status_code == 200
    assert provider.get.call_count == 2
    assert (
        relay.call_args_list[-1].kwargs["headers"]["e2b-traffic-access-token"]
        == "tok-new"
    )

    # Request 3 uses the refreshed cached tok-new without another provider.get call.
    r3 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r3.status_code == 200
    assert provider.get.call_count == 2


def test_ingress_does_not_replay_webhook_when_refreshed_preview_is_unchanged(
    settings, monkeypatch
):
    _attempt, token = _make_attempt_and_token(
        settings, monkeypatch, provider_ref="sbx-same-preview"
    )
    same_preview = SandboxPreview(
        url="https://sandbox.invalid",
        headers={"e2b-traffic-access-token": "tok-steady"},
    )
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-same-preview")
    provider.create_preview_url.return_value = same_preview
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    relay = Mock(
        side_effect=[
            SimpleNamespace(status_code=200, content=b"OK", headers={}),
            SimpleNamespace(status_code=401, content=b"bad sig", headers={}),
        ]
    )
    monkeypatch.setattr(ingress.requests, "request", relay)

    # Request 1 warms cache.
    r1 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r1.status_code == 200

    # Request 2 gets 401 from app; refreshed preview is identical -> no duplicate POST.
    r2 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r2.status_code == 401
    assert r2.content == b"bad sig"
    assert provider.get.call_count == 2
    assert relay.call_count == 2


def test_ingress_invalidates_and_retries_on_stale_host_connection_error(
    settings, monkeypatch
):
    _attempt, token = _make_attempt_and_token(
        settings, monkeypatch, provider_ref="sbx-stale-host"
    )
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-stale-host")
    provider.create_preview_url.side_effect = [
        SandboxPreview(url="https://old-host.invalid", headers={"X-Tok": "1"}),
        SandboxPreview(url="https://new-host.invalid", headers={"X-Tok": "2"}),
    ]
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )

    def _fake_relay(method, url, **kwargs):
        if url.startswith("https://old-host.invalid") and relay.call_count >= 2:
            raise requests.ConnectionError("stale host unreachable")
        return SimpleNamespace(status_code=200, content=b"OK", headers={})

    relay = Mock(side_effect=_fake_relay)
    monkeypatch.setattr(ingress.requests, "request", relay)

    r1 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r1.status_code == 200

    r2 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r2.status_code == 200
    assert provider.get.call_count == 2
    assert relay.call_args_list[-1].args[1].startswith("https://new-host.invalid")


def test_ingress_falls_back_cleanly_when_cache_backend_fails(settings, monkeypatch):
    _attempt, token = _make_attempt_and_token(
        settings, monkeypatch, provider_ref="sbx-cache-down"
    )
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-cache-down")
    provider.create_preview_url.return_value = SandboxPreview(
        url="https://sandbox.invalid", headers={"X-Tok": "live"}
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    monkeypatch.setattr(
        sandbox_relay.cache, "get", Mock(side_effect=RuntimeError("redis down"))
    )
    monkeypatch.setattr(
        sandbox_relay.cache, "set", Mock(side_effect=RuntimeError("redis down"))
    )
    relay = Mock(
        return_value=SimpleNamespace(status_code=200, content=b"OK", headers={})
    )
    monkeypatch.setattr(ingress.requests, "request", relay)

    response = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert response.status_code == 200
    assert provider.get.call_count == 1


def test_sandbox_preview_respects_bounded_cache_ttl(monkeypatch):
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-ttl")
    provider.create_preview_url.return_value = SandboxPreview(
        url="https://sandbox.invalid", headers={"X-Tok": "ttl"}
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    recorded_ttls: list[int] = []
    orig_set = sandbox_relay.cache.set

    def _spy_set(key, value, timeout=None):
        recorded_ttls.append(timeout)
        return orig_set(key, value, timeout=timeout)

    monkeypatch.setattr(sandbox_relay.cache, "set", _spy_set)

    sandbox_relay.sandbox_preview("sbx-ttl-1", 8080, expires_in_seconds=3600)
    sandbox_relay.sandbox_preview("sbx-ttl-2", 8080, expires_in_seconds=90)

    assert recorded_ttls[0] == sandbox_relay.PREVIEW_CACHE_MAX_TTL_SECONDS
    assert recorded_ttls[1] == 90 - sandbox_relay.PREVIEW_CACHE_SAFETY_MARGIN_SECONDS


def test_ingress_streams_response_and_enforces_max_bytes_with_cached_preview(
    settings, monkeypatch
):
    _attempt, token = _make_attempt_and_token(
        settings, monkeypatch, provider_ref="sbx-stream-cap"
    )
    provider = Mock()
    provider.get.return_value = SimpleNamespace(sandbox_id="sbx-stream-cap")
    provider.create_preview_url.return_value = SandboxPreview(
        url="https://sandbox.invalid", headers={"X-Tok": "stream"}
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    monkeypatch.setattr(ingress, "MAX_RESPONSE_BYTES", 50)

    class _ChunkedUpstream:
        status_code = 200
        headers = {"Content-Type": "application/octet-stream"}

        def __init__(self):
            self.chunks_read = 0
            self.closed = False

        def iter_content(self, chunk_size=None):
            for _ in range(10):
                self.chunks_read += 1
                yield b"a" * 30

        def close(self):
            self.closed = True

    first_ok = SimpleNamespace(status_code=200, content=b"ok", headers={})
    oversized = _ChunkedUpstream()
    relay = Mock(side_effect=[first_ok, oversized])
    monkeypatch.setattr(ingress.requests, "request", relay)

    # First call warms cache; second uses cached preview and hits the byte cap.
    r1 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r1.status_code == 200

    r2 = HostedHarnessIngressProxyView.as_view()(
        APIRequestFactory().generic("POST", "/", b"{}", "application/json"),
        token=token,
    )
    assert r2.status_code == 502
    assert relay.call_args_list[1].kwargs["stream"] is True
    assert oversized.chunks_read == 2
    assert oversized.closed is True
    assert provider.get.call_count == 1
