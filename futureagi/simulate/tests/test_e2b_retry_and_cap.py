"""Unit tests for E2B 429/5xx retry backoff and platform concurrency cap."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from simulate.services.hosted_sandbox import e2b as e2b_mod
from simulate.services.hosted_sandbox.base import (
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderError,
    SandboxProviderRetryableError,
)


def _fake_e2b_module():
    class SandboxException(Exception):
        def __init__(self, msg="", status_code=None, retry_after=None):
            super().__init__(msg)
            self.status_code = status_code
            self.retry_after = retry_after

    class SandboxNotFoundException(SandboxException):
        pass

    class FileNotFoundException(SandboxException):
        pass

    class RateLimitException(SandboxException):
        pass

    return SimpleNamespace(
        SandboxException=SandboxException,
        SandboxNotFoundException=SandboxNotFoundException,
        FileNotFoundException=FileNotFoundException,
        RateLimitException=RateLimitException,
        Sandbox=SimpleNamespace(),
    )


@pytest.fixture(autouse=True)
def _reset_slots():
    e2b_mod._ACTIVE_SANDBOX_SLOTS.clear()
    yield
    e2b_mod._ACTIVE_SANDBOX_SLOTS.clear()


def test_call_retries_429_and_succeeds(monkeypatch):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS", 4, raising=False
    )
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS", 0.0, raising=False
    )

    calls = {"count": 0}

    def flaky():
        calls["count"] += 1
        if calls["count"] < 3:
            raise fake_e2b.RateLimitException("rate limited", status_code=429)
        return "ok"

    assert e2b_mod._call(flaky) == "ok"
    assert calls["count"] == 3


def test_call_retries_5xx_and_raises_retryable_on_exhaustion(monkeypatch):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS", 3, raising=False
    )
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS", 0.0, raising=False
    )

    calls = {"count": 0}

    def always_503():
        calls["count"] += 1
        raise fake_e2b.SandboxException(
            "upstream unavailable", status_code=503, retry_after=0.0
        )

    with pytest.raises(SandboxProviderRetryableError) as exc_info:
        e2b_mod._call(always_503)

    assert exc_info.value.status_code == 503
    assert calls["count"] == 3


def test_call_does_not_retry_not_found_or_400(monkeypatch):
    fake_e2b = _fake_e2b_module()
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS", 4, raising=False
    )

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


def test_platform_concurrency_cap_enforced_and_released(monkeypatch):
    fake_e2b = _fake_e2b_module()
    created = []

    def fake_create(**kwargs):
        idx = len(created) + 1
        sbx = SimpleNamespace(
            sandbox_id=f"sbx-{idx}",
            traffic_access_token="tok",
            commands=SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(exit_code=0)),
            kill=lambda: True,
        )
        created.append(sbx)
        return sbx

    fake_e2b.Sandbox.create = fake_create
    monkeypatch.setitem(sys.modules, "e2b", fake_e2b)
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_MAX_CONCURRENT", 2, raising=False
    )
    monkeypatch.setattr(e2b_mod.settings, "E2B_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_E2B_TEMPLATE_BUILD_ID", "build-1", raising=False
    )
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_E2B_TEMPLATE_REFERENCE", "tpl-1:build-1", raising=False
    )
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_E2B_TEMPLATE_CPU_UNITS", 4, raising=False
    )
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_E2B_TEMPLATE_MEMORY_MB", 8192, raising=False
    )
    monkeypatch.setattr(e2b_mod.settings, "ALK_E2B_TEMPLATE_DISK_GB", 10, raising=False)
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_E2B_MAX_TTL_SECONDS", 3600, raising=False
    )

    provider = e2b_mod.E2BSandboxRuntimeProvider()
    spec = SandboxLaunchSpec(
        cpu_units=2,
        memory_mb=4096,
        disk_gb=5,
        ttl_seconds=600,
        os_user="svc-control",
        labels={},
    )

    first = provider.create(spec, timeout=30)
    second = provider.create(spec, timeout=30)

    with pytest.raises(SandboxProviderRetryableError) as exc_info:
        provider.create(spec, timeout=30)
    assert exc_info.value.status_code == 429

    # Releasing a sandbox frees a slot for the next create.
    assert provider.delete(first, timeout=10, wait=True) is True
    third = provider.create(spec, timeout=30)
    assert third.id == "sbx-3"
    assert provider.delete(second, timeout=10, wait=True) is True
    assert provider.delete(third, timeout=10, wait=True) is True
    assert len(e2b_mod._ACTIVE_SANDBOX_SLOTS) == 0


def test_retry_delay_honors_retry_after_header(monkeypatch):
    monkeypatch.setattr(
        e2b_mod.settings, "ALK_HOSTED_SANDBOX_RETRY_MAX_SECONDS", 10.0, raising=False
    )
    assert e2b_mod._retry_delay_seconds(0, 3.5) == 3.5
    assert e2b_mod._retry_delay_seconds(0, 99.0) == 10.0
    exc = SimpleNamespace(response=SimpleNamespace(headers={"Retry-After": "4"}))
    assert e2b_mod._extract_retry_after(exc) == 4.0
