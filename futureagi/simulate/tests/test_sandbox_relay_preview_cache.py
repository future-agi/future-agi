"""Tests for sandbox relay preview caching, invalidation, and bounded streaming."""

from __future__ import annotations

import ast
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.services import hosted_harness_ingress, sandbox_relay
from simulate.services.hosted_sandbox.base import (
    SandboxNotFoundError,
    SandboxPreview,
)


class _DictCache:
    def __init__(self) -> None:
        self.store: dict[str, object] = {}
        self.timeouts: dict[str, int | None] = {}

    def get(self, key: str, default=None):
        return self.store.get(key, default)

    def set(self, key: str, value, timeout=None):
        self.store[key] = value
        self.timeouts[key] = timeout

    def delete(self, key: str):
        self.store.pop(key, None)


def _fake_provider(name: str = "e2b"):
    calls = {"get": 0, "preview": 0}

    class _Provider:
        def __init__(self) -> None:
            self.name = name

        def get(self, ref: str, *, request_timeout: int = 30):
            calls["get"] += 1
            return SimpleNamespace(ref=ref, seq=calls["get"])

        def create_preview_url(self, sandbox, port: int, *, expires_in_seconds: int):
            calls["preview"] += 1
            return SandboxPreview(
                url=f"https://{sandbox.ref}-{port}-v{calls['preview']}.e2b.example",
                headers={"X-Preview-Token": f"tok-{calls['preview']}"},
            )

    return _Provider(), calls


def test_sandbox_preview_caches_by_provider_ref_and_port(monkeypatch):
    fake_cache = _DictCache()
    provider, calls = _fake_provider()

    monkeypatch.setattr(sandbox_relay, "cache", fake_cache)
    monkeypatch.setattr(
        sandbox_relay.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )

    p1 = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    p2 = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    assert p1 == p2
    assert calls["get"] == 1
    assert calls["preview"] == 1

    # Different port or provider_ref must miss cache cleanly.
    p3 = sandbox_relay.sandbox_preview("sbx-1", 9090, expires_in_seconds=300)
    p4 = sandbox_relay.sandbox_preview("sbx-2", 8080, expires_in_seconds=300)
    assert p3.url != p1.url
    assert p4.url != p1.url
    assert calls["get"] == 3
    assert calls["preview"] == 3


def test_sandbox_preview_cache_error_fails_open(monkeypatch):
    broken_cache = MagicMock()
    broken_cache.get.side_effect = OSError("redis unreachable")
    broken_cache.set.side_effect = OSError("redis unreachable")
    provider, calls = _fake_provider()

    monkeypatch.setattr(sandbox_relay, "cache", broken_cache)
    monkeypatch.setattr(
        sandbox_relay.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )

    preview = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    assert preview.url.startswith("https://sbx-1-8080-")
    assert calls["get"] == 1
    assert calls["preview"] == 1


def test_sandbox_preview_invalidate_and_bypass_cache_refreshes_preview(monkeypatch):
    fake_cache = _DictCache()
    provider, calls = _fake_provider()

    monkeypatch.setattr(sandbox_relay, "cache", fake_cache)
    monkeypatch.setattr(
        sandbox_relay.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )

    first = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    assert first.headers["X-Preview-Token"] == "tok-1"

    sandbox_relay.invalidate_sandbox_preview("sbx-1", 8080)
    second = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    assert second.headers["X-Preview-Token"] == "tok-2"
    assert calls["get"] == 2

    third = sandbox_relay.sandbox_preview(
        "sbx-1", 8080, expires_in_seconds=300, bypass_cache=True
    )
    assert third.headers["X-Preview-Token"] == "tok-3"
    assert calls["get"] == 3

    # Bypass also refreshes the cache so subsequent normal call hits v3.
    fourth = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    assert fourth.headers["X-Preview-Token"] == "tok-3"
    assert calls["get"] == 3


def test_sandbox_preview_ttl_bounded_by_grant_expiry(monkeypatch):
    fake_cache = _DictCache()
    provider, _calls = _fake_provider()

    monkeypatch.setattr(sandbox_relay, "cache", fake_cache)
    monkeypatch.setattr(
        sandbox_relay.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )

    sandbox_relay.sandbox_preview("sbx-long", 8080, expires_in_seconds=600)
    sandbox_relay.sandbox_preview("sbx-short", 8080, expires_in_seconds=12)

    timeouts = list(fake_cache.timeouts.values())
    assert len(timeouts) == 2
    assert (
        timeouts[0] is not None
        and timeouts[0] <= sandbox_relay.PREVIEW_CACHE_MAX_TTL_SECONDS
    )
    assert timeouts[1] is not None and 1 <= timeouts[1] <= 12


def test_proxy_ingress_request_invalidates_and_retries_once_on_401_or_connection_error(
    monkeypatch,
):
    grant = hosted_harness_ingress.IngressGrant(
        attempt_id=uuid.uuid4(),
        port=8080,
        expires_at=time.time() + 300,
    )
    attempt = SimpleNamespace(id=grant.attempt_id, provider_ref="sbx-retry-1")
    monkeypatch.setattr(hosted_harness_ingress, "_grant_from_token", lambda _t: grant)
    monkeypatch.setattr(hosted_harness_ingress, "_active_attempt", lambda _g: attempt)

    preview_calls: list[bool] = []

    def fake_preview(ref, port, *, expires_in_seconds, bypass_cache=False):
        preview_calls.append(bypass_cache)
        ver = len(preview_calls)
        return SandboxPreview(
            url=f"https://sbx-v{ver}.e2b.example",
            headers={"X-Token": f"t{ver}"},
        )

    invalidated: list[tuple[str, int]] = []
    monkeypatch.setattr(hosted_harness_ingress, "sandbox_preview", fake_preview)
    monkeypatch.setattr(
        hosted_harness_ingress,
        "invalidate_sandbox_preview",
        lambda ref, port: invalidated.append((ref, port)),
    )

    class _FakeResp:
        def __init__(self, status_code: int, body: bytes) -> None:
            self.status_code = status_code
            self.headers = {"Content-Type": "text/plain"}
            self._body = body
            self.closed = False

        def iter_content(self, chunk_size=65536):
            yield self._body

        def close(self):
            self.closed = True

    first_resp = _FakeResp(401, b"stale token")
    second_resp = _FakeResp(200, b"ok")
    responses = [first_resp, second_resp]

    monkeypatch.setattr(
        hosted_harness_ingress.requests,
        "request",
        lambda *a, **kw: responses.pop(0),
    )

    req = SimpleNamespace(
        method="POST",
        headers={"Content-Type": "application/json"},
        META={"QUERY_STRING": ""},
        read=lambda _n: b"{}",
    )

    resp = hosted_harness_ingress.proxy_ingress_request(req, "tok", "webhook")
    assert resp.status_code == 200
    assert resp.content == b"ok"
    assert preview_calls == [False, True]
    assert invalidated == [("sbx-retry-1", 8080)]
    assert first_resp.closed is True
    assert second_resp.closed is True


def test_read_bounded_response_stops_streaming_at_max_response_bytes():
    chunks_yielded = 0

    class _HugeStreamResp:
        status_code = 200
        headers: dict[str, str] = {}
        raw = None

        def iter_content(self, chunk_size=65536):
            nonlocal chunks_yielded
            for _ in range(100):
                chunks_yielded += 1
                yield b"x" * 1024

    with pytest.raises(sandbox_relay.RelayResponseTooLargeError):
        sandbox_relay.read_bounded_response(
            _HugeStreamResp(),
            method="GET",
            max_bytes=2048,
            deadline=time.monotonic() + 10.0,
        )
    # Must stop immediately on chunk 3 (3072 > 2048), never draining all 100 chunks.
    assert chunks_yielded == 3

    class _SmallStreamResp:
        status_code = 200
        headers: dict[str, str] = {}
        raw = None

        def iter_content(self, chunk_size=65536):
            yield b"hello "
            yield b"world"

    data = sandbox_relay.read_bounded_response(
        _SmallStreamResp(),
        method="GET",
        max_bytes=2048,
        deadline=time.monotonic() + 10.0,
    )
    assert data == b"hello world"


def test_sandbox_preview_evicts_cache_on_sandbox_not_found(monkeypatch):
    fake_cache = _DictCache()
    provider, calls = _fake_provider()
    alive = {"sbx-1": True}
    orig_get = provider.get

    def maybe_get(ref: str, *, request_timeout: int = 30):
        if not alive.get(ref, False):
            raise SandboxNotFoundError(f"sandbox {ref} gone")
        return orig_get(ref, request_timeout=request_timeout)

    monkeypatch.setattr(provider, "get", maybe_get)
    monkeypatch.setattr(sandbox_relay, "cache", fake_cache)
    monkeypatch.setattr(
        sandbox_relay.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )

    first = sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=300)
    assert first.url.startswith("https://")
    assert len(fake_cache.store) == 1

    # Sandbox disappears: a bypass probe must raise SandboxNotFoundError AND evict the stale entry.
    alive["sbx-1"] = False
    with pytest.raises(SandboxNotFoundError):
        sandbox_relay.sandbox_preview(
            "sbx-1", 8080, expires_in_seconds=60, bypass_cache=True
        )
    assert fake_cache.store == {}

    # Subsequent non-bypass lookup must also observe SandboxNotFoundError rather than stale cache.
    with pytest.raises(SandboxNotFoundError):
        sandbox_relay.sandbox_preview("sbx-1", 8080, expires_in_seconds=60)
    assert calls["get"] == 1


def test_rl_sessions_sandbox_gone_bypasses_preview_cache_and_drop_preview_evicts():
    src = (
        Path(__file__).resolve().parents[1] / "services" / "rl_sessions.py"
    ).read_text()
    tree = ast.parse(src)
    funcs = {
        node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }

    assert "_sandbox_gone" in funcs
    sandbox_gone_calls = [
        node
        for node in ast.walk(funcs["_sandbox_gone"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "sandbox_preview"
    ]
    assert len(sandbox_gone_calls) == 1
    bypass_kw = next(
        (kw for kw in sandbox_gone_calls[0].keywords if kw.arg == "bypass_cache"),
        None,
    )
    assert (
        bypass_kw is not None
        and isinstance(bypass_kw.value, ast.Constant)
        and bypass_kw.value.value is True
    ), "_sandbox_gone must pass bypass_cache=True to sandbox_preview"

    assert "_drop_preview" in funcs
    drop_calls = {
        node.func.id
        for node in ast.walk(funcs["_drop_preview"])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "invalidate_sandbox_preview" in drop_calls
