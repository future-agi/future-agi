"""Parity tests for hosted sandbox memory pause/resume, snapshots, and coding-agent templates."""

from __future__ import annotations

import inspect
import sys
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

try:
    import e2b as real_e2b
    from e2b.exceptions import (
        InvalidArgumentException,
    )
    from e2b.exceptions import (
        SandboxException as RealSandboxException,
    )
    from e2b.exceptions import (
        SandboxNotFoundException as RealSandboxNotFoundException,
    )
    from e2b.sandbox.sandbox_api import (
        SnapshotInfo as RealSnapshotInfo,
    )
    from e2b.sandbox.sandbox_api import (
        resolve_snapshot_memory,
    )
except ImportError:
    real_e2b = None

    class InvalidArgumentException(Exception):
        pass

    class RealSandboxException(Exception):
        pass

    class RealSandboxNotFoundException(RealSandboxException):
        pass

    class RealSnapshotInfo:
        def __init__(self, *, snapshot_id: str, names=()):
            self.snapshot_id = snapshot_id
            self.names = list(names)

    def resolve_snapshot_memory(mode_name, mode, keep_memory=None):
        del mode_name, keep_memory
        return mode == "full"


from simulate.services.hosted_sandbox import (
    DaytonaSandboxRuntimeProvider,
    E2BSandboxRuntimeProvider,
    SandboxCapacityError,
    SandboxLaunchSpec,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxSnapshotInfo,
    sandbox_runtime_policy,
)
from simulate.services.hosted_sandbox import e2b as e2b_mod


def _configure_e2b(settings, **overrides):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.E2B_API_KEY = "e2b-test-key"
    settings.ALK_E2B_TEMPLATE_REFERENCE = "futureagi/base:build-1"
    settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-1"
    settings.ALK_E2B_DESKTOP_TEMPLATE_REFERENCE = "futureagi/desktop:build-d1"
    settings.ALK_E2B_CODING_AGENT_TEMPLATE_REFERENCE = (
        "futureagi/coding-agent:build-ca1"
    )
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 10
    settings.ALK_E2B_MAX_TTL_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_MAX_CONCURRENT = 2
    for key, val in overrides.items():
        setattr(settings, key, val)


def _spec(**overrides):
    data = {
        "cpu_units": 2,
        "memory_mb": 2048,
        "disk_gb": 10,
        "ttl_seconds": 600,
        "os_user": "svc-control",
        "labels": {"env": "test"},
    }
    data.update(overrides)
    return SandboxLaunchSpec(**data)


def _fake_sandbox_cls_spec():
    if real_e2b is not None:
        return real_e2b.Sandbox

    class _FallbackSandboxSpec:
        def pause(self, keep_memory=None, *, mode=None, strict=False, **opts):
            del keep_memory, mode, strict, opts

        def set_paused_retention(self, paused_retention, **opts):
            del paused_retention, opts

        def create_snapshot(self, name=None, *, mode=None, **opts):
            del name, mode, opts

    return _FallbackSandboxSpec


def _autospec_raw_sandbox(sandbox_id: str, calls: list, *, fail_pause: bool = False):
    raw = create_autospec(_fake_sandbox_cls_spec(), instance=True, spec_set=False)
    raw.sandbox_id = sandbox_id
    raw.traffic_access_token = "tok"
    raw.commands = SimpleNamespace(
        run=lambda *args, **kwargs: SimpleNamespace(exit_code=0)
    )
    raw.files = SimpleNamespace()

    def _pause(keep_memory=None, *, mode=None, strict=False, **opts):
        del strict, opts
        # Reproduce real e2b 2.67.1 validation: passing both raises InvalidArgumentException.
        if keep_memory is not None and mode is not None:
            raise InvalidArgumentException(
                "Pass either mode or the deprecated keep_memory, not both."
            )
        resolve_snapshot_memory("mode", mode, keep_memory)
        if fail_pause:
            raise RealSandboxException("500: pause failed")
        calls.append(("pause", sandbox_id, keep_memory, mode))
        return True

    def _set_paused_retention(paused_retention, **opts):
        del opts
        calls.append(("set_paused_retention", sandbox_id, paused_retention))

    def _create_snapshot(name=None, *, mode=None, **opts):
        del opts
        calls.append(("create_snapshot", sandbox_id, name, mode))
        return RealSnapshotInfo(
            snapshot_id="snap-created",
            names=[f"futureagi/{name}:v1"] if name else [],
        )

    assert inspect.signature(_pause).parameters.keys() >= inspect.signature(
        _fake_sandbox_cls_spec().pause
    ).parameters.keys() - {"self"}
    raw.pause = _pause
    raw.set_paused_retention = _set_paused_retention
    raw.create_snapshot = _create_snapshot
    return raw


def test_e2b_coding_agent_template_selection_and_policy(settings, monkeypatch):
    _configure_e2b(settings)
    e2b_mod.reset_platform_slots()
    monkeypatch.setitem(
        sys.modules, "e2b", SimpleNamespace(Sandbox=_fake_sandbox_cls_spec())
    )

    provider = E2BSandboxRuntimeProvider()
    assert provider.supports_memory_pause is True
    assert not hasattr(provider, "supports_snapshot_retention")
    assert provider.supports_coding_agent_template is True

    assert (
        provider.template_reference_for_needs(["coding_agent"])
        == "futureagi/coding-agent:build-ca1"
    )
    assert (
        provider.template_reference_for_needs("python, coding-agent")
        == "futureagi/coding-agent:build-ca1"
    )
    assert (
        provider.template_reference_for_needs(["desktop", "coding_agent"])
        == "futureagi/desktop:build-d1"
    )
    assert provider.template_reference_for_needs(None) == "futureagi/base:build-1"

    policy = sandbox_runtime_policy()
    assert policy.supports_memory_pause is True
    assert not hasattr(policy, "supports_snapshot_retention")
    assert policy.supports_coding_agent_template is True


def test_e2b_pause_resume_and_slot_accounting(settings, monkeypatch):
    _configure_e2b(settings)
    e2b_mod.reset_platform_slots()
    calls = []
    connect_behavior = {"mode": "ok"}

    class FakeSandboxCls:
        @staticmethod
        def create(**kwargs):
            calls.append(("create", kwargs.get("template")))
            return _autospec_raw_sandbox("sbx-123", calls)

        @staticmethod
        def connect(sandbox_id, *, timeout=None, on_resume="restore", **kwargs):
            del kwargs
            if connect_behavior["mode"] == "transient_error":
                raise RealSandboxException("503: upstream busy")
            if connect_behavior["mode"] == "not_found":
                raise RealSandboxNotFoundException("404: missing")
            calls.append(("connect", sandbox_id, timeout, on_resume))
            return _autospec_raw_sandbox(sandbox_id, calls)

    monkeypatch.setitem(
        sys.modules,
        "e2b",
        SimpleNamespace(
            Sandbox=FakeSandboxCls,
            SandboxException=RealSandboxException,
            SandboxNotFoundException=RealSandboxNotFoundException,
        ),
    )
    provider = E2BSandboxRuntimeProvider()
    sandbox = provider.create(
        _spec(labels={"environment_needs": "coding_agent"}), timeout=30
    )
    assert calls[0] == ("create", "futureagi/coding-agent:build-ca1")
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1

    # Pause sends ONLY `mode="full"`, releases slot, and applies retention AFTER pause.
    assert provider.pause(sandbox, keep_memory=True, retention_seconds=7200) is True
    pause_idx = calls.index(("pause", "sbx-123", None, "full"))
    ret_idx = calls.index(("set_paused_retention", "sbx-123", 7200))
    assert pause_idx < ret_idx
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 0

    # Enforce SDK paused retention range (3600..3153600000).
    for invalid_retention in (-5, 0, 3599, 3_153_600_001, True):
        with pytest.raises(SandboxProviderConfigurationError):
            provider.pause(
                sandbox, keep_memory=True, retention_seconds=invalid_retention
            )

    # get() on a paused sandbox must reserve a slot (since connect auto-resumes).
    _configure_e2b(settings, ALK_HOSTED_SANDBOX_MAX_CONCURRENT=1)
    assert e2b_mod._reserve_platform_slot("sbx-other", lease_ttl_seconds=300) is True
    with pytest.raises(SandboxCapacityError):
        provider.get("sbx-123")
    e2b_mod._PLATFORM_SLOT_STORE.release("sbx-other")

    reconnected = provider.get("sbx-123")
    assert reconnected.id == "sbx-123"
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1

    # While running (slot already held), transient connect error must NOT release the slot.
    connect_behavior["mode"] = "transient_error"
    settings.ALK_HOSTED_SANDBOX_RETRY_ATTEMPTS = 1
    with pytest.raises(SandboxProviderError):
        provider.resume("sbx-123", timeout=900)
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1

    connect_behavior["mode"] = "ok"
    resumed = provider.resume("sbx-123", timeout=900)
    assert resumed.id == "sbx-123"
    assert ("connect", "sbx-123", 900, "restore") in calls
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1

    # Failed pause must never call set_paused_retention.
    calls.clear()
    failing_sandbox = e2b_mod.E2BSandbox(
        _autospec_raw_sandbox("sbx-fail", calls, fail_pause=True), "svc-control"
    )
    with pytest.raises(SandboxProviderError):
        provider.pause(failing_sandbox, keep_memory=False, retention_seconds=7200)
    assert not any(c[0] == "set_paused_retention" for c in calls)


def test_e2b_legacy_sdk_pause_receives_only_keep_memory(settings, monkeypatch):
    _configure_e2b(settings)
    calls = []

    class LegacyRawSandbox:
        sandbox_id = "sbx-legacy"
        traffic_access_token = ""
        commands = SimpleNamespace()
        files = SimpleNamespace()

        def pause(self, keep_memory=True, **opts):
            calls.append((keep_memory, opts))
            return True

    monkeypatch.setitem(
        sys.modules, "e2b", SimpleNamespace(Sandbox=_fake_sandbox_cls_spec())
    )
    provider = E2BSandboxRuntimeProvider()
    sbx = e2b_mod.E2BSandbox(LegacyRawSandbox(), "svc-control")

    assert provider.pause(sbx, keep_memory=False) is True
    assert calls == [(False, {})]


def test_e2b_snapshots_scoped_and_match_real_snapshot_info(settings, monkeypatch):
    _configure_e2b(settings)
    e2b_mod.reset_platform_slots()
    calls = []
    deleted_ids = []

    class EmptyLoopPaginator:
        has_next = True

        def next_items(self):
            return []

    class ScopedPaginator:
        has_next = False

        def next_items(self):
            return [
                RealSnapshotInfo(
                    snapshot_id="snap-1",
                    names=["futureagi/checkpoint-1:v1"],
                )
            ]

    class FakeSandboxCls:
        @staticmethod
        def list_snapshots(
            sandbox_id=None, limit=None, next_token=None, name=None, **opts
        ):
            del next_token, opts
            calls.append(("list_snapshots", sandbox_id, name, limit))
            if name == "empty-loop":
                return EmptyLoopPaginator()
            return ScopedPaginator()

        @staticmethod
        def delete_snapshot(snapshot_id, **opts):
            del opts
            deleted_ids.append(snapshot_id)
            return True

    monkeypatch.setitem(
        sys.modules,
        "e2b",
        SimpleNamespace(
            Sandbox=FakeSandboxCls,
            SandboxException=RealSandboxException,
            SandboxNotFoundException=RealSandboxNotFoundException,
        ),
    )
    provider = E2BSandboxRuntimeProvider()
    sbx = e2b_mod.E2BSandbox(_autospec_raw_sandbox("sbx-snap", calls), "svc-control")

    created = provider.create_snapshot(sbx, name="before-upgrade")
    assert isinstance(created, SandboxSnapshotInfo)
    assert created.id == "snap-created"
    assert created.names == ("futureagi/before-upgrade:v1",)
    assert created.name == "futureagi/before-upgrade:v1"
    assert created.mode == "filesystem"

    # Unscoped list_snapshots is rejected cleanly.
    with pytest.raises(SandboxProviderConfigurationError, match="sandbox_id"):
        provider.list_snapshots(limit=5)

    listed = provider.list_snapshots(sandbox_id="sbx-snap", limit=5)
    assert ("list_snapshots", "sbx-snap", None, 5) in calls
    assert len(listed) == 1
    assert listed[0].id == "snap-1"
    assert listed[0].names == ("futureagi/checkpoint-1:v1",)
    assert listed[0].mode is None

    # Infinite has_next with empty batches breaks cleanly instead of spinning forever.
    assert provider.list_snapshots(sandbox_id="sbx-snap", name="empty-loop") == []

    # Scoped delete refuses unknown snapshot for another sandbox.
    assert provider.delete_snapshot("snap-other", sandbox_id="sbx-snap") is False
    assert provider.delete_snapshot("snap-1", sandbox_id="sbx-snap") is True
    assert deleted_ids == ["snap-1"]

    with pytest.raises(SandboxProviderConfigurationError):
        provider.create_snapshot(sbx, mode="bogus")


def test_daytona_pause_resume_and_refuses_memory_pause(settings, monkeypatch):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "daytona-key"
    settings.ALK_DAYTONA_SNAPSHOT = "futureagi/daytona:v1"
    settings.ALK_DAYTONA_DOCKERFILE = ""
    calls = []

    class FakeRawDaytonaSandbox:
        id = "dtn-1"
        fs = SimpleNamespace()
        process = SimpleNamespace()

        def pause(self, timeout=60):
            calls.append(("pause", timeout))

        def start(self, timeout=60):
            calls.append(("start", timeout))

    class FakeDaytona:
        def __init__(self, _config):
            self._sb = FakeRawDaytonaSandbox()

        def get(self, _sandbox_id, *, request_timeout=None):
            del request_timeout
            return self._sb

    fake_module = SimpleNamespace(
        Daytona=FakeDaytona,
        DaytonaConfig=lambda **kw: SimpleNamespace(**kw),
    )
    monkeypatch.setitem(sys.modules, "daytona", fake_module)

    provider = DaytonaSandboxRuntimeProvider()
    assert provider.supports_memory_pause is False
    assert not hasattr(provider, "supports_snapshot_retention")
    assert sandbox_runtime_policy().supports_memory_pause is False

    sb = provider.get("dtn-1")
    with pytest.raises(SandboxProviderConfigurationError, match="memory-preserving"):
        provider.pause(sb, keep_memory=True)
    with pytest.raises(SandboxProviderConfigurationError, match="retention"):
        provider.pause(sb, keep_memory=False, retention_seconds=3600)

    assert provider.pause(sb, keep_memory=False) is True
    resumed = provider.resume("dtn-1", timeout=45)
    assert resumed.id == "dtn-1"
    assert calls == [("pause", 60), ("start", 45)]
