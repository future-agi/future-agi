"""Parity tests for hosted sandbox memory pause/resume, snapshots, and coding-agent templates."""

from __future__ import annotations

import functools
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


class _FallbackClassMethodVariant:
    """Mimics ``e2b.sandbox.utils.class_method_variant`` when e2b is not installed."""

    def __init__(self, class_method_name: str):
        self.class_method_name = class_method_name
        self.method = None

    def __call__(self, method):
        self.method = method
        return self

    def __get__(self, obj, objtype=None):
        @functools.wraps(self.method)
        def _wrapper(*args, **kwargs):
            if obj is not None:
                return self.method(obj, *args, **kwargs)
            if args and objtype is not None and isinstance(args[0], objtype):
                return self.method(args[0], *args[1:], **kwargs)
            return getattr(objtype, self.class_method_name)(*args, **kwargs)

        return _wrapper


class _FallbackSandboxSpec:
    @classmethod
    def create(cls, **opts):
        del opts

    @_FallbackClassMethodVariant("_cls_connect_sandbox")
    def connect(self, timeout=None, *, on_resume="restore", **opts):
        del timeout, on_resume, opts

    @classmethod
    def _cls_connect_sandbox(
        cls, sandbox_id, timeout=None, logger=None, *, on_resume="restore", **opts
    ):
        del sandbox_id, timeout, logger, on_resume, opts

    @_FallbackClassMethodVariant("_cls_get_info")
    def get_info(self, **opts):
        del opts

    @classmethod
    def _cls_get_info(cls, sandbox_id, **opts):
        del sandbox_id, opts

    def pause(self, keep_memory=None, *, mode=None, strict=False, **opts):
        del keep_memory, mode, strict, opts

    def set_paused_retention(self, paused_retention, **opts):
        del paused_retention, opts

    def create_snapshot(self, name=None, *, mode=None, **opts):
        del name, mode, opts

    @_FallbackClassMethodVariant("_cls_list_snapshots")
    def list_snapshots(self, limit=None, next_token=None, name=None, **opts):
        del limit, next_token, name, opts

    @classmethod
    def _cls_list_snapshots(
        cls, sandbox_id=None, limit=None, next_token=None, name=None, **opts
    ):
        del sandbox_id, limit, next_token, name, opts

    @classmethod
    def delete_snapshot(cls, snapshot_id, **opts):
        del snapshot_id, opts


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


def _build_parity_sandbox_cls(
    *,
    calls: list,
    connect_behavior: dict | None = None,
    sandbox_states: dict[str, str] | None = None,
    paginator_factory=None,
    deleted_ids: list | None = None,
):
    base_cls = _fake_sandbox_cls_spec()
    connect_mode = connect_behavior or {"mode": "ok"}
    states = sandbox_states if sandbox_states is not None else {}

    class _ParitySandboxCls(base_cls):
        @classmethod
        def create(cls, **kwargs):
            calls.append(("create", kwargs.get("template")))
            return _autospec_raw_sandbox("sbx-123", calls)

        @classmethod
        def _cls_connect_sandbox(
            cls,
            sandbox_id,
            timeout=None,
            logger=None,
            *,
            on_resume="restore",
            **opts,
        ):
            del logger, opts
            if connect_mode["mode"] == "transient_error":
                raise RealSandboxException("503: upstream busy")
            if connect_mode["mode"] == "not_found":
                raise RealSandboxNotFoundException("404: missing")
            calls.append(("connect", sandbox_id, timeout, on_resume))
            return _autospec_raw_sandbox(sandbox_id, calls)

        @classmethod
        def _cls_get_info(cls, sandbox_id, **opts):
            del opts
            calls.append(("get_info", sandbox_id))
            if sandbox_id not in states:
                raise RealSandboxNotFoundException("404: missing")
            return SimpleNamespace(sandbox_id=sandbox_id, state=states[sandbox_id])

        @classmethod
        def _cls_list_snapshots(
            cls,
            sandbox_id=None,
            limit=None,
            next_token=None,
            name=None,
            **opts,
        ):
            del next_token, opts
            calls.append(("list_snapshots", sandbox_id, name, limit))
            if paginator_factory is not None:
                return paginator_factory(sandbox_id, name, limit)
            return []

        @classmethod
        def delete_snapshot(cls, snapshot_id, **opts):
            del opts
            if deleted_ids is not None:
                deleted_ids.append(snapshot_id)
            return True

    # Ensure list_snapshots on the class retains the real class_method_variant
    # instance signature (no sandbox_id) so a signature-check regression fails.
    assert (
        "sandbox_id"
        not in inspect.signature(_ParitySandboxCls.list_snapshots).parameters
    )
    if real_e2b is not None:
        for method_name in (
            "_cls_connect_sandbox",
            "_cls_get_info",
            "_cls_list_snapshots",
        ):
            assert inspect.signature(
                getattr(_ParitySandboxCls, method_name)
            ).parameters.keys() <= (
                inspect.signature(
                    getattr(real_e2b.Sandbox, method_name)
                ).parameters.keys()
            )
    return _ParitySandboxCls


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
    sandbox_states = {"sbx-123": "running"}
    sandbox_cls = _build_parity_sandbox_cls(
        calls=calls,
        connect_behavior=connect_behavior,
        sandbox_states=sandbox_states,
    )

    monkeypatch.setitem(
        sys.modules,
        "e2b",
        SimpleNamespace(
            Sandbox=sandbox_cls,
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
    sandbox_states["sbx-123"] = "paused"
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
    sandbox_states["sbx-123"] = "running"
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


def test_e2b_get_preserves_long_lease_and_allows_running_at_cap(settings, monkeypatch):
    _configure_e2b(settings, ALK_HOSTED_SANDBOX_MAX_CONCURRENT=1)
    e2b_mod.reset_platform_slots()
    calls = []
    sandbox_states = {
        "sbx-123": "running",
        "sbx-running-unslotted": "running",
        "sbx-paused": "paused",
    }
    sandbox_cls = _build_parity_sandbox_cls(
        calls=calls,
        sandbox_states=sandbox_states,
    )
    monkeypatch.setitem(
        sys.modules,
        "e2b",
        SimpleNamespace(
            Sandbox=sandbox_cls,
            SandboxException=RealSandboxException,
            SandboxNotFoundException=RealSandboxNotFoundException,
        ),
    )

    provider = E2BSandboxRuntimeProvider()
    provider.create(_spec(ttl_seconds=3600), timeout=60)
    lease_before = e2b_mod._PLATFORM_SLOT_STORE._local_slots["sbx-123"]

    # Calling get() on a held sandbox at full cap succeeds and NEVER shortens the 3660s lease.
    got = provider.get("sbx-123")
    assert got.id == "sbx-123"
    assert e2b_mod._PLATFORM_SLOT_STORE._local_slots["sbx-123"] == lease_before

    # Redis non-Lua fallback & Lua script both guard against shortening held leases.
    assert '"GT"' in e2b_mod._ACQUIRE_SLOT_LUA
    zadd_calls = []

    class _FakeRedisNoEval:
        def eval(self, *_args, **_kwargs):
            raise NotImplementedError

        def zremrangebyscore(self, *_args):
            return 0

        def zscore(self, _key, _member):
            return 9_999_999_999.0

        def zcard(self, _key):
            return 1

        def zadd(self, key, mapping):
            zadd_calls.append((key, mapping))
            return 0

        def pttl(self, _key):
            return 999_999_999

        def pexpire(self, *_args):
            return 1

    fake_store = e2b_mod._PlatformSandboxSlotStore()
    monkeypatch.setattr(fake_store, "_redis", lambda: _FakeRedisNoEval())
    assert fake_store.acquire_slot("sbx-123", cap=1, lease_ttl_seconds=120) == (
        True,
        False,
    )
    assert zadd_calls == []

    # With cap=1 held by sbx-123, get() on an unslotted PAUSED sandbox raises SandboxCapacityError
    # without calling Sandbox.connect, whereas an unslotted RUNNING sandbox still connects cleanly.
    calls.clear()
    with pytest.raises(SandboxCapacityError):
        provider.get("sbx-paused")
    assert not any(c[0] == "connect" and c[1] == "sbx-paused" for c in calls)

    with pytest.raises(SandboxCapacityError):
        provider.resume("sbx-paused", timeout=600)

    running_got = provider.get("sbx-running-unslotted")
    assert running_got.id == "sbx-running-unslotted"
    assert ("get_info", "sbx-running-unslotted") in calls
    assert ("connect", "sbx-running-unslotted", None, "restore") in calls
    assert "sbx-123" in e2b_mod._PLATFORM_SLOT_STORE._local_slots
    assert e2b_mod._PLATFORM_SLOT_STORE.active_count() == 1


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

    sandbox_cls = _build_parity_sandbox_cls(
        calls=calls,
        paginator_factory=lambda _sid, name, _limit: (
            EmptyLoopPaginator() if name == "empty-loop" else ScopedPaginator()
        ),
        deleted_ids=deleted_ids,
    )

    monkeypatch.setitem(
        sys.modules,
        "e2b",
        SimpleNamespace(
            Sandbox=sandbox_cls,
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
