"""Unit tests for single-flight coalescing of concurrent agent version contract readings."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import threading
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch


@dataclass
class _StubReadOutcome:
    status: str
    code: str = ""
    message: str = ""
    retryable: bool = False
    commit_sha: str = ""
    details: dict[str, Any] | None = None


class _InMemoryCache:
    """Thread-safe minimal cache stub supporting add/get/delete."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[str, Any] = {}

    def add(self, key: str, value: Any, timeout: int | None = None) -> bool:
        del timeout
        with self._lock:
            if key in self._store:
                return False
            self._store[key] = value
            return True

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._store.get(key, default)

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)


def _load_tasks_module():
    """Import real harness_agent_versions when Django is configured, else load standalone."""
    try:
        from django.conf import settings

        if settings.configured:
            return importlib.import_module("simulate.tasks.harness_agent_versions")
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[2]
    tasks_path = repo_root / "simulate" / "tasks" / "harness_agent_versions.py"

    stubs: dict[str, types.ModuleType] = {}

    def _pkg(name: str) -> types.ModuleType:
        if name not in stubs:
            mod = types.ModuleType(name)
            mod.__path__ = []  # type: ignore[attr-defined]
            stubs[name] = mod
        return stubs[name]

    for pkg_name in (
        "structlog",
        "django",
        "django.db",
        "django.core",
        "django.core.cache",
        "simulate",
        "simulate.temporal",
        "simulate.temporal.constants",
        "simulate.services",
        "simulate.services.agent_reading_sandbox",
        "simulate.services.agent_reading",
        "simulate.services.sandbox_admission",
        "tfc",
        "tfc.temporal",
        "tfc.temporal.drop_in",
        "tfc.logging",
        "tfc.logging.temporal",
        "tfc.logging.temporal.context",
    ):
        _pkg(pkg_name)

    class _NoopLogger:
        def info(self, *_a: Any, **_kw: Any) -> None:
            pass

        def warning(self, *_a: Any, **_kw: Any) -> None:
            pass

        def error(self, *_a: Any, **_kw: Any) -> None:
            pass

    stubs["structlog"].get_logger = lambda *_a, **_kw: _NoopLogger()  # type: ignore[attr-defined]
    stubs["django.db"].close_old_connections = lambda: None  # type: ignore[attr-defined]
    stubs["django.core.cache"].cache = _InMemoryCache()  # type: ignore[attr-defined]
    stubs["simulate.temporal.constants"].READING_ACTIVITY_TIMEOUT_SECONDS = 900  # type: ignore[attr-defined]
    stubs["tfc.temporal.drop_in"].temporal_activity = (  # type: ignore[attr-defined]
        lambda **_kw: lambda fn: fn
    )
    stubs["tfc.logging.temporal.context"].try_activity_info = lambda: None  # type: ignore[attr-defined]

    class _CapacityDeferred(Exception):
        pass

    stubs["simulate.services.sandbox_admission"].AgentReadingCapacityDeferred = (  # type: ignore[attr-defined]
        _CapacityDeferred
    )
    stubs["simulate.services.agent_reading"].gateway_failure_kind = (  # type: ignore[attr-defined]
        lambda *_a, **_kw: None
    )
    sandbox_mod = stubs["simulate.services.agent_reading_sandbox"]
    sandbox_mod.CRASHED = "crashed"  # type: ignore[attr-defined]
    sandbox_mod.READING_STOPPED = "reading_stopped"  # type: ignore[attr-defined]
    sandbox_mod.ReadOutcome = _StubReadOutcome  # type: ignore[attr-defined]
    sandbox_mod.read_version_contract = lambda *_a, **_kw: _StubReadOutcome("stored")  # type: ignore[attr-defined]

    for name, mod in stubs.items():
        sys.modules.setdefault(name, mod)

    spec = importlib.util.spec_from_file_location(
        "simulate.tasks.harness_agent_versions", tasks_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_TASKS = _load_tasks_module()


def _sandbox_module():
    return importlib.import_module("simulate.services.agent_reading_sandbox")


def _cache_module():
    return importlib.import_module("django.core.cache")


def test_concurrent_builds_of_same_version_coalesce_to_single_reading() -> None:
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    ReadOutcome = sandbox_mod.ReadOutcome

    leader_entered = threading.Event()
    allow_leader_finish = threading.Event()
    stored_versions: set[str] = set()
    sandbox_launches: list[str] = []

    def fake_read_version_contract(version_id: str, **_kw: Any):
        if version_id in stored_versions:
            return ReadOutcome("skipped", code="already_stored")
        sandbox_launches.append(version_id)
        leader_entered.set()
        assert allow_leader_finish.wait(timeout=5.0)
        stored_versions.add(version_id)
        return ReadOutcome("stored")

    outcomes: list[Any] = []
    errors: list[BaseException] = []

    def run_build(env_id: str) -> None:
        try:
            outcomes.append(_TASKS._read_contract("ver-same-1", environment_id=env_id))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", fake_read_version_contract),
    ):
        t1 = threading.Thread(target=run_build, args=("env-1",))
        t2 = threading.Thread(target=run_build, args=("env-2",))
        t1.start()
        assert leader_entered.wait(timeout=5.0)
        t2.start()
        # Give follower time to observe the held lease before leader completes.
        threading.Event().wait(0.05)
        allow_leader_finish.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert not errors
    assert sandbox_launches == ["ver-same-1"]
    assert sorted((o.status, o.code) for o in outcomes) == [
        ("skipped", "already_stored"),
        ("stored", ""),
    ]
    assert fake_cache.get(_TASKS._contract_read_lock_key("ver-same-1")) is None


def test_different_versions_read_in_parallel_without_blocking() -> None:
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    ReadOutcome = sandbox_mod.ReadOutcome

    both_entered = threading.Barrier(2, timeout=5.0)

    def fake_read_version_contract(version_id: str, **_kw: Any):
        both_entered.wait()
        return ReadOutcome("stored", code=version_id)

    results: list[str] = []

    def run_version(vid: str) -> None:
        out = _TASKS._read_contract(vid)
        results.append(out.code)

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", fake_read_version_contract),
    ):
        t1 = threading.Thread(target=run_version, args=("ver-a",))
        t2 = threading.Thread(target=run_version, args=("ver-b",))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert sorted(results) == ["ver-a", "ver-b"]


def test_waiting_follower_stops_immediately_when_build_is_cancelled() -> None:
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    fake_cache.add(_TASKS._contract_read_lock_key("ver-cancel"), "other-owner")

    called = False

    def fake_read_version_contract(*_a: Any, **_kw: Any):
        nonlocal called
        called = True
        return sandbox_mod.ReadOutcome("stored")

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", fake_read_version_contract),
    ):
        outcome = _TASKS._read_contract("ver-cancel", still_wanted=lambda: False)

    assert called is False
    assert outcome.status == "failed"
    assert outcome.code == sandbox_mod.READING_STOPPED
    assert outcome.retryable is False
    assert fake_cache.get(_TASKS._contract_read_lock_key("ver-cancel")) == "other-owner"


def test_follower_runs_reading_after_leader_fails() -> None:
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    ReadOutcome = sandbox_mod.ReadOutcome

    leader_entered = threading.Event()
    allow_leader_fail = threading.Event()
    calls: list[str] = []

    def fake_read_version_contract(version_id: str, **_kw: Any):
        calls.append(version_id)
        if len(calls) == 1:
            leader_entered.set()
            assert allow_leader_fail.wait(timeout=5.0)
            return ReadOutcome("failed", code="transient", retryable=False)
        return ReadOutcome("stored")

    outcomes: list[Any] = []

    def run_build() -> None:
        outcomes.append(_TASKS._read_contract("ver-retry"))

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", fake_read_version_contract),
    ):
        t1 = threading.Thread(target=run_build)
        t2 = threading.Thread(target=run_build)
        t1.start()
        assert leader_entered.wait(timeout=5.0)
        t2.start()
        threading.Event().wait(0.05)
        allow_leader_fail.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

    assert len(calls) == 2
    assert sorted(o.status for o in outcomes) == ["failed", "stored"]
    assert fake_cache.get(_TASKS._contract_read_lock_key("ver-retry")) is None


def test_cache_backend_error_fails_open_without_blocking_reading() -> None:
    sandbox_mod = _sandbox_module()

    class _BrokenCache:
        def add(self, *_a: Any, **_kw: Any) -> bool:
            raise RuntimeError("redis down")

        def get(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("redis down")

        def delete(self, *_a: Any, **_kw: Any) -> None:
            raise RuntimeError("redis down")

    with (
        patch.object(_cache_module(), "cache", _BrokenCache()),
        patch.object(
            sandbox_mod,
            "read_version_contract",
            lambda *_a, **_kw: sandbox_mod.ReadOutcome("stored"),
        ),
    ):
        outcome = _TASKS._read_contract("ver-broken-cache")

    assert outcome.status == "stored"


def test_stopping_leader_build_does_not_stop_reading_while_sibling_waits() -> None:
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    ReadOutcome = sandbox_mod.ReadOutcome

    leader_wanted = False
    sibling_wanted = True
    observed_still_wanted: list[bool] = []

    def fake_read_version_contract(_version_id: str, **kw: Any):
        still_wanted = kw["still_wanted"]
        observed_still_wanted.append(bool(still_wanted()))
        return ReadOutcome("stored")

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", fake_read_version_contract),
    ):
        outcome = _TASKS._read_contract(
            "ver-sibling-alive",
            still_wanted=lambda: leader_wanted or sibling_wanted,
            wait_still_wanted=lambda: leader_wanted,
        )

    assert outcome.status == "stored"
    assert observed_still_wanted == [True]
