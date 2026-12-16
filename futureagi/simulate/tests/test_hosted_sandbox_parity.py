"""Parity tests for hosted sandbox memory pause/resume, snapshot retention, and coding-agent templates."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from simulate.services.hosted_sandbox import (
    DaytonaSandboxRuntimeProvider,
    E2BSandboxRuntimeProvider,
    SandboxLaunchSpec,
    SandboxProviderConfigurationError,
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
    settings.ALK_E2B_PLATFORM_MAX_CONCURRENT_SANDBOXES = 2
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


def test_e2b_coding_agent_template_selection_and_policy(settings, monkeypatch):
    _configure_e2b(settings)
    e2b_mod.reset_platform_slots()
    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=object))

    provider = E2BSandboxRuntimeProvider()
    assert provider.supports_memory_pause is True
    assert provider.supports_snapshot_retention is True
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
    assert policy.supports_snapshot_retention is True
    assert policy.supports_coding_agent_template is True


def test_e2b_pause_resume_releases_and_reacquires_platform_slot(settings, monkeypatch):
    _configure_e2b(settings)
    e2b_mod.reset_platform_slots()
    calls = []

    class FakeRawSandbox:
        def __init__(self, sandbox_id="sbx-123"):
            self.sandbox_id = sandbox_id
            self.traffic_access_token = "tok"
            self.commands = SimpleNamespace(
                run=lambda *args, **kwargs: SimpleNamespace(exit_code=0)
            )
            self.files = SimpleNamespace()

        def set_paused_retention(self, paused_retention):
            calls.append(("set_paused_retention", paused_retention))

        def pause(self, keep_memory=None, *, mode=None):
            calls.append(("pause", keep_memory, mode))
            return True

    fake_raw = FakeRawSandbox()

    class FakeSandboxCls:
        @staticmethod
        def create(**kwargs):
            calls.append(("create", kwargs.get("template")))
            return fake_raw

        @staticmethod
        def connect(sandbox_id, *, timeout=None, on_resume="restore", **kwargs):
            del kwargs
            calls.append(("connect", sandbox_id, timeout, on_resume))
            return FakeRawSandbox(sandbox_id)

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=FakeSandboxCls))
    provider = E2BSandboxRuntimeProvider()
    sandbox = provider.create(_spec(labels={"environment_needs": "coding_agent"}), timeout=30)
    assert calls[0] == ("create", "futureagi/coding-agent:build-ca1")
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1

    assert provider.pause(sandbox, keep_memory=True, retention_seconds=7200) is True
    assert ("set_paused_retention", 7200) in calls
    assert ("pause", True, "full") in calls
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 0

    resumed = provider.resume(sandbox.id, timeout=900)
    assert resumed.id == "sbx-123"
    assert ("connect", "sbx-123", 900, "restore") in calls
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1

    with pytest.raises(SandboxProviderConfigurationError):
        provider.pause(sandbox, keep_memory=True, retention_seconds=-5)


def test_e2b_snapshots_and_retention(settings, monkeypatch):
    _configure_e2b(settings)
    e2b_mod.reset_platform_slots()
    deleted_ids = []

    class FakeSnapshotInfo:
        def __init__(self, snapshot_id, name=None, mode="full"):
            self.snapshot_id = snapshot_id
            self.name = name
            self.mode = mode
            self.created_at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    class FakePaginator:
        has_next = False

        def next_items(self):
            return [FakeSnapshotInfo("snap-1", name="checkpoint-1", mode="full")]

    class FakeRawSandbox:
        sandbox_id = "sbx-snap"
        traffic_access_token = ""
        files = SimpleNamespace()
        commands = SimpleNamespace()

        def create_snapshot(self, name=None, *, mode=None):
            return FakeSnapshotInfo("snap-created", name=name, mode=mode)

    class FakeSandboxCls:
        @staticmethod
        def list_snapshots(*, limit=None, name=None, api_key=None):
            del limit, name, api_key
            return FakePaginator()

        @staticmethod
        def delete_snapshot(snapshot_id, *, api_key=None):
            del api_key
            deleted_ids.append(snapshot_id)
            return True

    monkeypatch.setitem(sys.modules, "e2b", SimpleNamespace(Sandbox=FakeSandboxCls))
    provider = E2BSandboxRuntimeProvider()
    sbx = e2b_mod.E2BSandbox(FakeRawSandbox(), "svc-control")

    created = provider.create_snapshot(
        sbx, name="before-upgrade", mode="full", retention_seconds=86400
    )
    assert isinstance(created, SandboxSnapshotInfo)
    assert created.id == "snap-created"
    assert created.mode == "full"
    assert created.retention_seconds == 86400
    assert created.expires_at == "2026-12-02T12:00:00+00:00"

    listed = provider.list_snapshots(limit=5)
    assert len(listed) == 1
    assert listed[0].id == "snap-1"
    assert provider.delete_snapshot("snap-1") is True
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
    assert provider.supports_snapshot_retention is False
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
