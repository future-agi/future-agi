"""Provider instance cache, and the guarantee that a timed-out E2B call is
never re-run."""

from __future__ import annotations

import sys
import threading
import types

import pytest

from simulate.services.hosted_sandbox import e2b as e2b_mod
from simulate.services.hosted_sandbox import factory as factory_mod
from simulate.services.hosted_sandbox.base import (
    SandboxProviderError,
    SandboxProviderRetryableError,
)

# Provider cache


def _use_fake_e2b(monkeypatch, settings, cls: type, api_key: str = "key-1") -> None:
    monkeypatch.setattr(factory_mod, "E2BSandboxRuntimeProvider", cls)
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.E2B_API_KEY = api_key
    settings.ALK_E2B_TEMPLATE_REFERENCE = "tpl:b1"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "b1"


def test_get_sandbox_provider_reuses_one_instance_until_cleared(monkeypatch, settings):
    created: list[object] = []

    class _FakeE2B:
        def __init__(self) -> None:
            created.append(self)

    _use_fake_e2b(monkeypatch, settings, _FakeE2B)

    first = factory_mod.get_sandbox_provider()
    second = factory_mod.get_sandbox_provider()
    assert first is second
    assert len(created) == 1

    factory_mod.clear_sandbox_provider_cache()
    third = factory_mod.get_sandbox_provider()
    assert third is not first
    assert len(created) == 2


def test_get_sandbox_provider_builds_new_instance_when_config_or_class_changes(
    monkeypatch, settings
):
    class _FakeOne:
        pass

    class _FakeTwo:
        pass

    _use_fake_e2b(monkeypatch, settings, _FakeOne, api_key="key-a")
    p1 = factory_mod.get_sandbox_provider()

    settings.E2B_API_KEY = "key-b"
    p2 = factory_mod.get_sandbox_provider()
    assert p2 is not p1

    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 4096
    p3 = factory_mod.get_sandbox_provider()
    assert p3 is not p2

    monkeypatch.setattr(factory_mod, "E2BSandboxRuntimeProvider", _FakeTwo)
    p4 = factory_mod.get_sandbox_provider()
    assert isinstance(p4, _FakeTwo)


def test_get_sandbox_provider_never_caches_a_failed_build(monkeypatch, settings):
    calls: list[int] = []

    class _Flaky:
        def __init__(self) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("sdk missing")

    _use_fake_e2b(monkeypatch, settings, _Flaky)
    with pytest.raises(RuntimeError):
        factory_mod.get_sandbox_provider()
    provider = factory_mod.get_sandbox_provider()
    assert isinstance(provider, _Flaky)
    assert factory_mod.get_sandbox_provider() is provider
    assert len(calls) == 2


def test_get_sandbox_provider_keys_daytona_on_its_settings(monkeypatch, settings):
    class _FakeDaytona:
        pass

    monkeypatch.setattr(factory_mod, "DaytonaSandboxRuntimeProvider", _FakeDaytona)
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "d-1"
    settings.ALK_DAYTONA_SNAPSHOT = "snap"
    settings.DAYTONA_TARGET = "us"
    p1 = factory_mod.get_sandbox_provider()
    assert factory_mod.get_sandbox_provider() is p1
    settings.DAYTONA_TARGET = "eu"
    assert factory_mod.get_sandbox_provider() is not p1


def test_get_sandbox_provider_keys_boxd_on_its_settings(monkeypatch, settings):
    class _FakeBoxdOne:
        pass

    class _FakeBoxdTwo:
        pass

    monkeypatch.setattr(factory_mod, "BoxdSandboxRuntimeProvider", _FakeBoxdOne)
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"
    settings.BOXD_API_KEY = "bxd-key-1"
    settings.ALK_BOXD_SNAPSHOT = "alk-hosted@1"
    settings.ALK_BOXD_SNAPSHOT_DIGEST = "sha256:" + "ab" * 32
    settings.BOXD_MACHINE_NAME_PREFIX = "futureagi-"
    settings.BOXD_ORG = "acme"
    settings.BOXD_REGION = "fra"

    first = factory_mod.get_sandbox_provider()
    assert isinstance(first, _FakeBoxdOne)
    assert factory_mod.get_sandbox_provider() is first

    changes = [
        ("BOXD_API_KEY", "bxd-key-2"),
        ("ALK_BOXD_SNAPSHOT", "alk-hosted@2"),
        ("ALK_BOXD_SNAPSHOT_DIGEST", "sha256:" + "cd" * 32),
        ("BOXD_MACHINE_NAME_PREFIX", "staging-"),
        ("BOXD_ORG", "other-org"),
        ("BOXD_REGION", "nyc"),
    ]
    previous = first
    for setting_name, new_value in changes:
        setattr(settings, setting_name, new_value)
        current = factory_mod.get_sandbox_provider()
        assert current is not previous, f"{setting_name} change reused cached provider"
        assert factory_mod.get_sandbox_provider() is current
        previous = current

    monkeypatch.setattr(factory_mod, "BoxdSandboxRuntimeProvider", _FakeBoxdTwo)
    replaced = factory_mod.get_sandbox_provider()
    assert isinstance(replaced, _FakeBoxdTwo)
    assert replaced is not previous


def test_cached_boxd_provider_isolates_sdk_client_per_thread(monkeypatch, settings):
    created_clients: list[object] = []

    class _FakeBoxdClient:
        def __init__(self, *, api_key, region=None, timeout=None) -> None:
            self.api_key = api_key
            self.region = region
            self.timeout = timeout
            created_clients.append(self)

    fake_sdk = types.ModuleType("boxd")
    fake_sdk.Boxd = _FakeBoxdClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boxd", fake_sdk)
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"
    settings.BOXD_API_KEY = "bxd-key-1"
    settings.ALK_BOXD_SNAPSHOT = "alk-hosted@1"
    settings.ALK_BOXD_SNAPSHOT_DIGEST = "sha256:" + "ab" * 32
    settings.BOXD_MACHINE_NAME_PREFIX = "futureagi-"
    settings.BOXD_ORG = "acme"
    settings.BOXD_REGION = "fra"

    provider = factory_mod.get_sandbox_provider()
    main_client = provider._client
    assert provider._client is main_client

    worker_results: list[tuple[object, object, object]] = []

    def _worker() -> None:
        worker_provider = factory_mod.get_sandbox_provider()
        c1 = worker_provider._client
        c2 = worker_provider._client
        worker_results.append((worker_provider, c1, c2))

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive()

    (worker_provider, c1, c2) = worker_results[0]
    assert worker_provider is provider
    assert c1 is c2
    assert c1 is not main_client
    assert len(created_clients) == 2


# A timed-out E2B call is not retried


def _fake_e2b_sdk() -> types.ModuleType:
    mod = types.ModuleType("e2b")
    base_err = type("SandboxException", (Exception,), {})
    mod.SandboxException = base_err  # type: ignore[attr-defined]
    mod.TimeoutException = type("TimeoutException", (base_err,), {})  # type: ignore[attr-defined]
    return mod


def test_e2b_call_does_not_rerun_a_timed_out_operation(monkeypatch, settings):
    """The SDK raises TimeoutException when a guest command runs past its own
    timeout; re-sending it would run the command (and its side effects) again."""
    fake_sdk = _fake_e2b_sdk()
    monkeypatch.setitem(sys.modules, "e2b", fake_sdk)
    settings.ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS = 4
    settings.ALK_HOSTED_SANDBOX_RETRY_BASE_SECONDS = 0
    calls: list[int] = []

    def op():
        calls.append(1)
        raise fake_sdk.TimeoutException("context deadline exceeded")

    with pytest.raises(SandboxProviderError) as raised:
        e2b_mod._call(op)
    assert len(calls) == 1
    assert raised.value.status_code == 408
    assert not isinstance(raised.value, SandboxProviderRetryableError)
