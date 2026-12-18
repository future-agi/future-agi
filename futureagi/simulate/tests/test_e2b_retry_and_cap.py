"""Unit tests for E2B>=2.49.1 SDK error mapping, retry backoff, and shared platform admission."""

from __future__ import annotations

import importlib.metadata
import os
import sys
import time
import uuid
from types import SimpleNamespace

import pytest
from packaging.version import Version

from simulate.services.hosted_sandbox import e2b as e2b_mod
from simulate.services.hosted_sandbox.base import (
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderError,
    SandboxProviderRetryableError,
)


class _FakeSharedRedis:
    """In-memory Redis ZSET test double shared across simulated worker processes."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.ttls_ms: dict[str, int] = {}
        self.eval_calls = 0

    def eval(self, script: str, numkeys: int, *args):
        assert numkeys == 1
        self.eval_calls += 1
        key = str(args[0])
        now = float(args[1])
        expires_at = float(args[2])
        self.zremrangebyscore(key, "-inf", now)
        if script is e2b_mod._ACQUIRE_SLOT_LUA:
            cap = int(args[3])
            slot_id = str(args[4])
            key_ttl_ms = int(args[5])
            bucket = self.zsets.setdefault(key, {})
            if slot_id in bucket:
                bucket[slot_id] = expires_at
                self._grow_key_ttl(key, key_ttl_ms)
                return [1, len(bucket)]
            if len(bucket) >= cap:
                return [0, len(bucket)]
            bucket[slot_id] = expires_at
            self._grow_key_ttl(key, key_ttl_ms)
            return [1, len(bucket)]
        if script is e2b_mod._REKEY_SLOT_LUA:
            old_id = str(args[3])
            new_id = str(args[4])
            key_ttl_ms = int(args[5])
            bucket = self.zsets.setdefault(key, {})
            bucket.pop(old_id, None)
            bucket[new_id] = expires_at
            self._grow_key_ttl(key, key_ttl_ms)
            return len(bucket)
        if script is e2b_mod._EXTEND_SLOT_LUA:
            slot_id = str(args[3])
            key_ttl_ms = int(args[4])
            bucket = self.zsets.setdefault(key, {})
            if slot_id in bucket:
                bucket[slot_id] = expires_at
                self._grow_key_ttl(key, key_ttl_ms)
                return 1
            return 0
        raise AssertionError("unexpected Lua script")

    def _grow_key_ttl(self, key: str, ttl_ms: int) -> None:
        # Mirrors the Lua grow_key_ttl helper: the key TTL is only raised.
        if self.pttl(key) < ttl_ms:
            self.pexpire(key, ttl_ms)

    def pttl(self, key: str) -> int:
        if key not in self.zsets:
            return -2
        return self.ttls_ms.get(key, -1)

    def zremrangebyscore(self, key: str, _min: str, max_score: float) -> int:
        bucket = self.zsets.get(key)
        if not bucket:
            return 0
        expired = [m for m, s in bucket.items() if s <= float(max_score)]
        for m in expired:
            bucket.pop(m, None)
        return len(expired)

    def zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(member)

    def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        bucket = self.zsets.setdefault(key, {})
        for member, score in mapping.items():
            bucket[str(member)] = float(score)
        return len(mapping)

    def zrem(self, key: str, *members: str) -> int:
        bucket = self.zsets.get(key)
        if not bucket:
            return 0
        removed = 0
        for member in members:
            if bucket.pop(str(member), None) is not None:
                removed += 1
        return removed

    def pexpire(self, key: str, ms: int) -> bool:
        self.ttls_ms[key] = int(ms)
        return True

    def delete(self, key: str) -> int:
        return 1 if self.zsets.pop(key, None) is not None else 0


def _fake_e2b_module():
    class SandboxException(Exception):
        def __init__(self, msg="", status_code=None, retry_after=None):
            super().__init__(msg)
            self.status_code = status_code
            self.retry_after = retry_after

    class SandboxNotFoundException(SandboxException):
        pass

    class SandboxNotRunningException(SandboxException):
        pass

    class FileNotFoundException(SandboxException):
        pass

    class RateLimitException(SandboxException):
        def __init__(self, msg="", status_code=429, retry_after=None):
            super().__init__(msg, status_code=status_code, retry_after=retry_after)

    class ServiceBusyException(Exception):
        status_code = 503

    return SimpleNamespace(
        SandboxException=SandboxException,
        SandboxNotFoundException=SandboxNotFoundException,
        SandboxNotRunningException=SandboxNotRunningException,
        FileNotFoundException=FileNotFoundException,
        RateLimitException=RateLimitException,
        ServiceBusyException=ServiceBusyException,
        Sandbox=SimpleNamespace(),
    )


def _configure_provider(settings) -> e2b_mod.E2BSandboxRuntimeProvider:
    settings.E2B_API_KEY = "test-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "tpl-test:build-1"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-1"
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 86400
    return e2b_mod.E2BSandboxRuntimeProvider()


def _spec(ttl_seconds: int = 600) -> SandboxLaunchSpec:
    return SandboxLaunchSpec(
        cpu_units=4,
        memory_mb=8192,
        disk_gb=10,
        ttl_seconds=ttl_seconds,
        os_user="svc-control",
        labels={"test": "1"},
        allowed_domains=(),
        unrestricted_egress=True,
    )


@pytest.fixture(autouse=True)
def _reset_slots():
    e2b_mod.reset_platform_slots()
    yield
    e2b_mod.reset_platform_slots()


def test_installed_e2b_sdk_is_2_49_1_or_newer_and_real_exceptions_translate():
    installed = Version(importlib.metadata.version("e2b"))
    assert installed >= Version("2.49.1")

    import e2b

    rate_limited = e2b_mod._translate_error(e2b.RateLimitException("too many requests"))
    assert isinstance(rate_limited, SandboxProviderRetryableError)
    assert rate_limited.status_code == 429

    busy = e2b_mod._translate_error(e2b.ServiceBusyException("no capacity"))
    assert isinstance(busy, SandboxProviderRetryableError)
    assert busy.status_code == 503

    missing = e2b_mod._translate_error(
        e2b.SandboxNotFoundException("gone", status_code=404)
    )
    assert isinstance(missing, SandboxNotFoundError)

    stopped = e2b_mod._translate_error(e2b.SandboxNotRunningException("was not found"))
    assert isinstance(stopped, SandboxNotFoundError)


def test_default_platform_concurrency_cap_setting_is_non_zero_and_opt_out_works(
    settings,
):
    assert settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT == 80
    assert e2b_mod._platform_concurrency_cap() == 80
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 0
    assert e2b_mod._platform_concurrency_cap() == 0


def test_call_retries_429_and_succeeds(monkeypatch, settings):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS = 4
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0.0

    calls = {"count": 0}

    def flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise fake_e2b.RateLimitException("rate limited", status_code=429)
        return "ok"

    assert e2b_mod._call(flaky) == "ok"
    assert calls["count"] == 3


def test_call_retries_5xx_and_service_busy_and_raises_retryable_on_exhaustion(
    monkeypatch, settings
):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS = 3
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0.0

    calls = {"count": 0}

    def always_busy():
        calls["count"] += 1
        raise fake_e2b.ServiceBusyException("upstream busy")

    with pytest.raises(SandboxProviderRetryableError) as exc_info:
        e2b_mod._call(always_busy)

    assert exc_info.value.status_code == 503
    assert calls["count"] == 3


def test_call_does_not_retry_not_found_or_400(monkeypatch, settings):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS = 4

    calls = {"count": 0}

    def not_found():
        calls["count"] += 1
        raise fake_e2b.SandboxNotFoundException("missing", status_code=404)

    with pytest.raises(SandboxNotFoundError):
        e2b_mod._call(not_found)
    assert calls["count"] == 1

    calls["count"] = 0

    def bad_request():
        calls["count"] += 1
        raise fake_e2b.SandboxException("bad request", status_code=400)

    with pytest.raises(SandboxProviderError) as exc_info:
        e2b_mod._call(bad_request)
    assert not isinstance(exc_info.value, SandboxProviderRetryableError)
    assert calls["count"] == 1


def test_shared_redis_platform_cap_across_pods_and_cross_pod_release(
    monkeypatch, settings
):
    shared_redis = _FakeSharedRedis()
    clock = {"now": 1_000.0}
    store_pod_a = e2b_mod._PlatformSandboxSlotStore(
        redis_client=shared_redis, clock=lambda: clock["now"]
    )
    store_pod_b = e2b_mod._PlatformSandboxSlotStore(
        redis_client=shared_redis, clock=lambda: clock["now"]
    )

    fake_e2b = _fake_e2b_module()
    created: list[SimpleNamespace] = []

    def fake_create(**kwargs):
        idx = len(created) + 1
        assert kwargs.get("idempotency_key", "").startswith("pending-")
        sbx = SimpleNamespace(
            sandbox_id=f"sbx-{idx}",
            traffic_access_token="tok",
            commands=SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(exit_code=0)),
            set_timeout=lambda _ttl: None,
            kill=lambda: True,
        )
        created.append(sbx)
        return sbx

    fake_e2b.Sandbox.create = fake_create
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 2

    # Pod A acquires 2 sandboxes via shared Redis Lua script.
    monkeypatch.setattr(e2b_mod, "_PLATFORM_SLOT_STORE", store_pod_a)
    provider_a = _configure_provider(settings)
    sbx1 = provider_a.create(_spec(ttl_seconds=300), timeout=60)
    sbx2 = provider_a.create(_spec(ttl_seconds=300), timeout=60)
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 2
    assert shared_redis.eval_calls >= 4  # acquire + rekey for each

    # Pod B shares the same Redis backend and is blocked by the platform-wide cap.
    monkeypatch.setattr(e2b_mod, "_PLATFORM_SLOT_STORE", store_pod_b)
    provider_b = _configure_provider(settings)
    with pytest.raises(SandboxProviderRetryableError) as exc_info:
        provider_b.create(_spec(ttl_seconds=300), timeout=60)
    assert exc_info.value.status_code == 429

    # Pod B deletes sbx1 (cross-process sweep): capacity frees up immediately.
    provider_b.delete(sbx1, timeout=10, wait=True)
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 1
    sbx3 = provider_b.create(_spec(ttl_seconds=300), timeout=60)
    assert sbx3.id == "sbx-3"
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 2

    # Direct sandbox.delete() also releases its Redis slot.
    sbx2.delete()
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 1


def test_sandbox_not_found_on_get_and_sweep_releases_shared_slot(monkeypatch, settings):
    shared_redis = _FakeSharedRedis()
    clock = {"now": 2_000.0}
    store = e2b_mod._PlatformSandboxSlotStore(
        redis_client=shared_redis, clock=lambda: clock["now"]
    )
    monkeypatch.setattr(e2b_mod, "_PLATFORM_SLOT_STORE", store)

    fake_e2b = _fake_e2b_module()
    sbx_raw = SimpleNamespace(
        sandbox_id="sbx-expired",
        traffic_access_token="tok",
        commands=SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(exit_code=0)),
        kill=lambda: True,
    )
    fake_e2b.Sandbox.create = lambda **kwargs: sbx_raw

    def fake_connect(sandbox_id, **_kwargs):
        raise fake_e2b.SandboxNotFoundException(
            f"{sandbox_id} not found", status_code=404
        )

    fake_e2b.Sandbox.connect = fake_connect
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 1

    provider = _configure_provider(settings)
    sbx = provider.create(_spec(ttl_seconds=300), timeout=60)
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 1

    # Cap is saturated while sbx-expired holds the slot.
    with pytest.raises(SandboxProviderRetryableError):
        provider.create(_spec(ttl_seconds=300), timeout=60)

    # Connecting to an already-expired sandbox (like RL sweep does) raises
    # SandboxNotFoundError and releases the platform slot immediately.
    with pytest.raises(SandboxNotFoundError):
        provider.get(sbx.id)
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 0

    # A new sandbox can now be admitted without waiting for TTL expiry.
    sbx_next = provider.create(_spec(ttl_seconds=300), timeout=60)
    assert sbx_next.id == "sbx-expired"
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 1

    # Explicit release_slot (invoked by RL sweep) is idempotent and frees capacity.
    provider.release_slot(sbx_next.id)
    provider.release_slot(sbx_next.id)
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 0


def test_ttl_expiry_and_renew_ttl_reclaim_or_extend_shared_slots(monkeypatch, settings):
    shared_redis = _FakeSharedRedis()
    clock = {"now": 5_000.0}
    store = e2b_mod._PlatformSandboxSlotStore(
        redis_client=shared_redis, clock=lambda: clock["now"]
    )
    monkeypatch.setattr(e2b_mod, "_PLATFORM_SLOT_STORE", store)

    fake_e2b = _fake_e2b_module()
    counter = {"n": 0}

    def fake_create(**_kwargs):
        counter["n"] += 1
        return SimpleNamespace(
            sandbox_id=f"sbx-ttl-{counter[chr(110)]}",
            traffic_access_token="tok",
            commands=SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(exit_code=0)),
            set_timeout=lambda _ttl: None,
            kill=lambda: True,
        )

    fake_e2b.Sandbox.create = fake_create
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 1

    provider = _configure_provider(settings)
    sbx1 = provider.create(_spec(ttl_seconds=120), timeout=60)
    # Lease is 120 + 60 = 180s -> expires at 5180.0.
    clock["now"] = 5_100.0
    # Renewing TTL extends the lease so the active sandbox is not prematurely evicted.
    provider.renew_ttl(sbx1, 600)
    clock["now"] = 5_250.0
    with pytest.raises(SandboxProviderRetryableError):
        provider.create(_spec(ttl_seconds=120), timeout=60)

    # Once past renewed lease (5100 + 600 + 60 = 5760), crashed/orphaned slot auto-reclaims.
    clock["now"] = 5_800.0
    sbx2 = provider.create(_spec(ttl_seconds=120), timeout=60)
    assert sbx2.id == "sbx-ttl-2"
    assert shared_redis.zcard(e2b_mod._PLATFORM_SLOT_KEY) == 1


def _long_then_short_lease(store) -> None:
    """A 2 h sandbox, then a create that reserves a pending slot and fails."""
    assert store.acquire("pending-long", cap=80, lease_ttl_seconds=180)
    store.rekey("pending-long", "sbx-long", lease_ttl_seconds=7_260)
    assert store.acquire("pending-short", cap=80, lease_ttl_seconds=180)
    store.release("pending-short")
    store.acquire("pending-short-2", cap=80, lease_ttl_seconds=120)
    store.rekey("pending-short-2", "sbx-short", lease_ttl_seconds=300)
    store.extend("sbx-short", lease_ttl_seconds=120)


@pytest.mark.parametrize("use_lua", [True, False])
def test_short_lease_never_shortens_key_ttl_below_a_live_long_lease(use_lua):
    shared_redis = _FakeSharedRedis()
    if not use_lua:
        shared_redis.eval = None  # non-Lua fallback branches
    store = e2b_mod._PlatformSandboxSlotStore(
        redis_client=shared_redis, clock=lambda: 10_000.0
    )
    _long_then_short_lease(store)
    key = e2b_mod._PLATFORM_SLOT_KEY
    long_lease_ms = (shared_redis.zscore(key, "sbx-long") - 10_000.0) * 1000
    assert long_lease_ms == 7_260_000
    assert shared_redis.pttl(key) >= long_lease_ms
    assert shared_redis.zcard(key) == 2


def test_real_redis_short_lease_keeps_long_lease_counted():
    """Runs the shipped Lua scripts on a real Redis (skips when none is set)."""
    redis = pytest.importorskip("redis")
    url = os.getenv("E2B_SLOT_TEST_REDIS_URL") or os.getenv("REDIS_URL")
    if not url:
        pytest.skip("requires a Redis for the slot scripts")
    try:
        client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        client.ping()
    except (redis.RedisError, OSError) as exc:  # pragma: no cover - environment
        pytest.skip(f"Redis unavailable: {type(exc).__name__}")
    key = f"test:e2b-slots:{uuid.uuid4().hex}"
    store = e2b_mod._PlatformSandboxSlotStore(redis_client=client, key=key)
    try:
        _long_then_short_lease(store)
        remaining_ms = (float(client.zscore(key, "sbx-long")) - time.time()) * 1000
        assert remaining_ms > 7_000_000
        assert client.pttl(key) > remaining_ms
        assert store.active_count() == 2
    finally:
        client.delete(key)


def test_retry_after_header_honoured_and_capped(settings):
    settings.ALK_HOSTED_SANDBOX_RETRY_MAX_SECONDS = 10.0
    assert e2b_mod._retry_delay_seconds(0, retry_after=2.5) == 2.5
    assert e2b_mod._retry_delay_seconds(0, retry_after=99.0) == 10.0


@pytest.mark.django_db
def test_rl_sessions_delete_sandbox_releases_slot_on_not_found(monkeypatch):
    from unittest.mock import MagicMock

    from simulate.services import rl_sessions

    released: list[str] = []
    provider = SimpleNamespace(
        get=lambda ref, request_timeout=None: (_ for _ in ()).throw(
            SandboxNotFoundError(f"{ref} expired")
        ),
        delete=lambda *_a, **_kw: True,
        release_slot=lambda ref: released.append(ref),
    )
    session = SimpleNamespace(
        id="sess-1",
        provider_ref="sbx-gone-123",
        sandbox_deleted_at=None,
        finished_at=None,
        log_key="",
        sandbox_session_id="",
        test_evaluation_id=None,
    )
    fake_manager = MagicMock()
    fake_manager.get.return_value = session
    monkeypatch.setattr(rl_sessions.RlSession, "no_workspace_objects", fake_manager)
    monkeypatch.setattr(
        rl_sessions.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )
    # Deleting a sandbox also settles the episode's billing; this test is
    # about the slot only.
    for hook in (
        "emit_interrupted_usage",
        "_emit_rl_sandbox_runtime_events",
        "_revoke_rl_ephemeral_gateway_key",
    ):
        monkeypatch.setattr(rl_sessions, hook, lambda *_a, **_kw: None)

    assert rl_sessions._delete_sandbox("sess-1") is True
    assert released == ["sbx-gone-123"]
