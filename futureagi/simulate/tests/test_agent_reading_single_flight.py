"""Unit tests for single-flight coalescing of concurrent agent version contract readings."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import sys
import threading
import types
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


@dataclass
class _StubReadOutcome:
    status: str
    code: str = ""
    message: str = ""
    retryable: bool = False
    commit_sha: str = ""
    details: dict[str, Any] | None = None


class _InMemoryCache:
    """Thread-safe minimal cache stub supporting add/set/get/touch/delete."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[str, Any] = {}
        self.add_timeouts: list[int | None] = []
        self.touch_calls: list[tuple[str, int | None]] = []

    def add(self, key: str, value: Any, timeout: int | None = None) -> bool:
        with self._lock:
            self.add_timeouts.append(timeout)
            if key in self._store:
                return False
            self._store[key] = value
            return True

    def set(self, key: str, value: Any, timeout: int | None = None) -> None:
        del timeout
        with self._lock:
            self._store[key] = value

    def touch(self, key: str, timeout: int | None = None) -> bool:
        with self._lock:
            if key not in self._store:
                return False
            self.touch_calls.append((key, timeout))
            return True

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._store.get(key, default)

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)


def _load_tasks_module():
    """Import real harness_agent_versions when Django is configured, else load standalone."""
    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            return importlib.import_module("simulate.tasks.harness_agent_versions")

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
        def debug(self, *_a: Any, **_kw: Any) -> None:
            pass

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
        return ReadOutcome("stored", commit_sha="deadbeef1234")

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
    assert sorted((o.status, o.code, o.commit_sha) for o in outcomes) == [
        ("skipped", "already_stored", "deadbeef1234"),
        ("stored", "", "deadbeef1234"),
    ]
    assert fake_cache.add_timeouts[0] == _TASKS._CONTRACT_READ_LOCK_TTL_SECONDS == 90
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


def test_follower_retries_after_leader_retryable_failure() -> None:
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
            return ReadOutcome("failed", code="transient", retryable=True)
        return ReadOutcome("stored", commit_sha="cafe9999")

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


def test_follower_reuses_leader_non_retryable_failure_without_second_sandbox() -> None:
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    ReadOutcome = sandbox_mod.ReadOutcome

    leader_entered = threading.Event()
    allow_leader_fail = threading.Event()
    calls: list[str] = []

    def fake_read_version_contract(version_id: str, **_kw: Any):
        calls.append(version_id)
        leader_entered.set()
        assert allow_leader_fail.wait(timeout=5.0)
        return ReadOutcome(
            "failed",
            code="invalid_agent",
            message="Agent entrypoint missing",
            retryable=False,
        )

    outcomes: list[Any] = []

    def run_build() -> None:
        outcomes.append(_TASKS._read_contract("ver-non-retryable"))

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

    assert calls == ["ver-non-retryable"]
    assert len(outcomes) == 2
    assert all(
        (o.status, o.code, o.message, o.retryable)
        == ("failed", "invalid_agent", "Agent entrypoint missing", False)
        for o in outcomes
    )
    assert fake_cache.get(_TASKS._contract_read_lock_key("ver-non-retryable")) is None


def test_cache_backend_error_fails_open_without_blocking_reading() -> None:
    sandbox_mod = _sandbox_module()

    class _BrokenCache:
        def add(self, *_a: Any, **_kw: Any) -> bool:
            raise RuntimeError("redis down")

        def set(self, *_a: Any, **_kw: Any) -> None:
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

    waiting_builds = {"build-leader": True, "build-sibling": True}
    leader_entered = threading.Event()
    allow_leader_check = threading.Event()
    stored_versions: set[str] = set()
    sandbox_launches: list[str] = []
    observed_still_wanted: list[bool] = []

    def any_waiting() -> bool:
        return any(waiting_builds.values())

    def fake_read_version_contract(version_id: str, **kw: Any):
        if version_id in stored_versions:
            return ReadOutcome("skipped", code="already_stored")
        sandbox_launches.append(version_id)
        leader_entered.set()
        assert allow_leader_check.wait(timeout=5.0)
        still_wanted = kw["still_wanted"]
        observed_still_wanted.append(bool(still_wanted()))
        stored_versions.add(version_id)
        return ReadOutcome("stored", commit_sha="sha-sibling")

    outcomes: dict[str, Any] = {}

    def run_build(build_id: str) -> None:
        outcomes[build_id] = _TASKS._read_contract(
            "ver-sibling-alive",
            environment_id=build_id,
            still_wanted=any_waiting,
            wait_still_wanted=lambda: waiting_builds[build_id],
        )

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", fake_read_version_contract),
    ):
        t_leader = threading.Thread(target=run_build, args=("build-leader",))
        t_sibling = threading.Thread(target=run_build, args=("build-sibling",))
        t_leader.start()
        assert leader_entered.wait(timeout=5.0)
        t_sibling.start()
        threading.Event().wait(0.05)
        # Leader build is cancelled while sibling build is still waiting.
        waiting_builds["build-leader"] = False
        allow_leader_check.set()
        t_leader.join(timeout=5.0)
        t_sibling.join(timeout=5.0)

    assert sandbox_launches == ["ver-sibling-alive"]
    assert observed_still_wanted == [True]
    assert outcomes["build-leader"].status == "stored"
    assert outcomes["build-sibling"].status == "skipped"
    assert outcomes["build-sibling"].code == "already_stored"
    assert outcomes["build-sibling"].commit_sha == "sha-sibling"


def _load_any_reading_waiting(
    *,
    reading_version_id_fn: Any,
    readings_of_fn: Any,
    job_model: Any,
) -> Any:
    """Load real harness_design_review.any_reading_waiting (via import or AST)."""
    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            mod = importlib.import_module("simulate.services.harness_design_review")
            return mod, mod.any_reading_waiting

    repo_root = Path(__file__).resolve().parents[2]
    src_path = repo_root / "simulate" / "services" / "harness_design_review.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    target = next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "any_reading_waiting"
        ),
        None,
    )
    assert target is not None, (
        "any_reading_waiting not found in harness_design_review.py"
    )
    future_import = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    module = ast.Module(body=[future_import, target], type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict[str, Any] = {
        "reading_version_id": reading_version_id_fn,
        "_readings_of": readings_of_fn,
        "HostedHarnessJob": job_model,
    }
    exec(compile(module, str(src_path), "exec"), ns)  # noqa: S102
    return None, ns["any_reading_waiting"]


def test_any_reading_waiting_covers_self_sibling_mismatch_and_missing_job() -> None:
    def _make_job_model(org_id: str | None) -> Any:
        qs = MagicMock()
        qs.values_list.return_value = qs
        qs.first.return_value = org_id
        mgr = MagicMock()
        mgr.filter.return_value = qs
        return types.SimpleNamespace(no_workspace_objects=mgr)

    def _make_readings_of(*, exists: bool) -> Any:
        qs = MagicMock()
        qs.exists.return_value = exists
        return MagicMock(return_value=qs)

    def _run_case(
        version_id: str,
        job_id: str,
        *,
        self_vid: str | None,
        org_id: str | None,
        sibling_exists: bool,
    ) -> tuple[bool, MagicMock]:
        readings_of = _make_readings_of(exists=sibling_exists)
        job_model = _make_job_model(org_id)
        mod, fn = _load_any_reading_waiting(
            reading_version_id_fn=lambda _jid: self_vid,
            readings_of_fn=readings_of,
            job_model=job_model,
        )
        if mod is not None:
            with (
                patch.object(mod, "reading_version_id", lambda _jid: self_vid),
                patch.object(mod, "_readings_of", readings_of),
                patch.object(mod, "HostedHarnessJob", job_model),
            ):
                return fn(version_id, job_id=job_id), readings_of
        return fn(version_id, job_id=job_id), readings_of

    # 1. Own build still waiting on this version -> True without sibling lookup.
    res, readings_of = _run_case(
        "ver-1", "job-1", self_vid="ver-1", org_id="org-1", sibling_exists=False
    )
    assert res is True
    readings_of.assert_not_called()

    # 2. Own build stopped, same-org sibling waiting on ver-1 -> True.
    res, readings_of = _run_case(
        "ver-1", "job-1", self_vid=None, org_id="org-1", sibling_exists=True
    )
    assert res is True
    readings_of.assert_called_once_with(["ver-1"], {"org-1"})

    # 3. Own build stopped, no same-org sibling waiting -> False.
    res, readings_of = _run_case(
        "ver-1", "job-1", self_vid=None, org_id="org-1", sibling_exists=False
    )
    assert res is False
    readings_of.assert_called_once_with(["ver-1"], {"org-1"})

    # 4. Missing job (org_id is None) -> False.
    res, readings_of = _run_case(
        "ver-1", "job-missing", self_vid=None, org_id=None, sibling_exists=True
    )
    assert res is False
    readings_of.assert_not_called()

    # 5. Own build retargeted to a different version, no sibling on ver-1 -> False.
    res, readings_of = _run_case(
        "ver-1", "job-1", self_vid="ver-other", org_id="org-1", sibling_exists=False
    )
    assert res is False
    readings_of.assert_called_once_with(["ver-1"], {"org-1"})


# The task wrapper checks a database connection an earlier test may have opened.
@pytest.mark.django_db
def test_read_agent_for_design_review_wires_sibling_and_self_wait_predicates() -> None:
    sandbox_mod = _sandbox_module()
    captured: dict[str, Any] = {}

    def fake_read_contract(version_id: str, **kw: Any):
        captured["version_id"] = version_id
        captured["still_wanted"] = kw.get("still_wanted")
        captured["wait_still_wanted"] = kw.get("wait_still_wanted")
        return sandbox_mod.ReadOutcome("stored", commit_sha="abc123")

    any_waiting_calls: list[tuple[str, str]] = []
    reading_vid_calls: list[str] = []

    def fake_reading_version_id(job_id: str) -> str | None:
        reading_vid_calls.append(job_id)
        # 1st call returns "ver-42"; 2nd retargets to "ver-other"; 3rd stops (None).
        if len(reading_vid_calls) == 1:
            return "ver-42"
        if len(reading_vid_calls) == 2:
            return "ver-other"
        return None

    def fake_any_reading_waiting(version_id: str, *, job_id: str) -> bool:
        any_waiting_calls.append((version_id, job_id))
        return True

    fake_review_mod = types.ModuleType("simulate.services.harness_design_review")
    fake_review_mod.reading_version_id = fake_reading_version_id  # type: ignore[attr-defined]
    fake_review_mod.any_reading_waiting = fake_any_reading_waiting  # type: ignore[attr-defined]
    fake_review_mod.open_review_after_reading = lambda *_a, **_kw: "opened"  # type: ignore[attr-defined]

    with (
        patch.dict(
            sys.modules,
            {"simulate.services.harness_design_review": fake_review_mod},
        ),
        patch.object(
            sandbox_mod,
            "capacity_wait_mode",
            lambda **_kw: nullcontext(),
            create=True,
        ),
        patch.object(_TASKS, "_read_contract", fake_read_contract),
        # The activity and its wrapper close old connections. After a database
        # test in the same process there is one, and this test may not touch it.
        patch("tfc.temporal.drop_in.decorator.close_old_connections", lambda: None),
        patch.object(_TASKS, "close_old_connections", lambda: None),
    ):
        result = _TASKS.read_agent_for_design_review("job-42")

    assert result == "opened"
    assert captured["version_id"] == "ver-42"
    assert callable(captured["still_wanted"])
    assert callable(captured["wait_still_wanted"])
    assert captured["still_wanted"]() is True
    assert any_waiting_calls == [("ver-42", "job-42")]
    # Retargeted to "ver-other" -> False; stopped (None) -> False.
    assert captured["wait_still_wanted"]() is False
    assert captured["wait_still_wanted"]() is False


def test_release_lease_does_not_delete_new_owners_lock_fallback_and_redis_lua() -> None:
    # 1. Fallback cache backend: stale token must not delete new owner's active lease.
    fake_cache = _InMemoryCache()
    lock_key = _TASKS._contract_read_lock_key("ver-stale")
    fake_cache.add(lock_key, "new-owner")
    with patch.object(_cache_module(), "cache", fake_cache):
        _TASKS._release_contract_read_lease("ver-stale", "stale-owner")
        assert fake_cache.get(lock_key) == "new-owner"
        _TASKS._release_contract_read_lease("ver-stale", "new-owner")
        assert fake_cache.get(lock_key) is None

    # 2. Redis backend: uses atomic Lua eval with encoded token and prefixed key.
    eval_calls: list[tuple[Any, ...]] = []

    class _FakeRedis:
        def eval(self, script: str, numkeys: int, key: str, value: Any) -> int:
            eval_calls.append((script, numkeys, key, value))
            return 1

    class _FakeRedisCacheClient:
        def get_client(self, *, write: bool = False) -> _FakeRedis:
            assert write is True
            return _FakeRedis()

        def encode(self, value: str) -> bytes:
            return f"enc:{value}".encode()

    class _FakeDjangoRedisCache:
        client = _FakeRedisCacheClient()

        def make_key(self, key: str) -> str:
            return f":1:{key}"

    with patch.object(_cache_module(), "cache", _FakeDjangoRedisCache()):
        _TASKS._release_contract_read_lease("ver-lua", "tok-123")

    assert len(eval_calls) == 1
    script, numkeys, key, value = eval_calls[0]
    assert script == _TASKS._RELEASE_LOCK_LUA
    assert numkeys == 1
    assert key == f":1:{_TASKS._contract_read_lock_key('ver-lua')}"
    assert value == b"enc:tok-123"


def test_lease_refresh_lua_pexpire_retries_transient_errors_and_stops_on_loss() -> None:
    # 1. Redis backend: refresh uses token-guarded Lua PEXPIRE with 90s ms TTL
    #    and distinguishes token loss (False) from transient error (None).
    eval_calls: list[tuple[Any, ...]] = []
    redis_responses: list[Any] = [1, RuntimeError("redis blip"), 1, 0]

    class _FakeRedis:
        def eval(
            self, script: str, numkeys: int, key: str, value: Any, ttl_ms: int
        ) -> int:
            eval_calls.append((script, numkeys, key, value, ttl_ms))
            nxt = redis_responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return int(nxt)

    class _FakeRedisCacheClient:
        def get_client(self, *, write: bool = False) -> _FakeRedis:
            assert write is True
            return _FakeRedis()

        def encode(self, value: str) -> bytes:
            return f"enc:{value}".encode()

    class _FakeDjangoRedisCache:
        client = _FakeRedisCacheClient()

        def make_key(self, key: str) -> str:
            return f":1:{key}"

    with patch.object(_cache_module(), "cache", _FakeDjangoRedisCache()):
        # Initial direct check verifies Lua script, key, encoded token, and 90s ms TTL.
        assert _TASKS._refresh_contract_read_lease("ver-pexpire", "tok-1") is True
        # Refresher thread: 1st tick raises transient error (keeps looping!),
        # 2nd tick succeeds (returns 1), 3rd tick sees Lua 0 (token lost -> exits).
        with patch.object(
            _TASKS, "_CONTRACT_READ_LOCK_REFRESH_SECONDS", 0.01, create=True
        ):
            stop_event, thread = _TASKS._start_contract_read_lease_refresher(
                "ver-pexpire", "tok-1"
            )
            assert thread is not None
            thread.join(timeout=2.0)
            assert not thread.is_alive(), "refresher must stop when Lua returns 0"
            stop_event.set()

    assert len(eval_calls) == 4
    script, numkeys, key, value, ttl_ms = eval_calls[0]
    assert script == _TASKS._REFRESH_LOCK_LUA
    assert numkeys == 1
    assert key == f":1:{_TASKS._contract_read_lock_key('ver-pexpire')}"
    assert value == b"enc:tok-1"
    assert ttl_ms == _TASKS._CONTRACT_READ_LOCK_TTL_SECONDS * 1000 == 90_000

    # 2. Active lease refreshes on a fresh lock and a retry with the same
    #    workflow_id cannot steal an active attempt's lease.
    fake_cache = _InMemoryCache()
    sandbox_mod = _sandbox_module()
    lock_key = _TASKS._contract_read_lock_key("ver-fresh-refresh")
    read_started = threading.Event()
    allow_finish = threading.Event()

    def slow_read(_version_id: str, **_kw: Any):
        read_started.set()
        assert allow_finish.wait(timeout=5.0)
        return sandbox_mod.ReadOutcome("stored", commit_sha="fresh123")

    fake_info = types.SimpleNamespace(
        workflow_id="same-wf-1", workflow_run_id="run-1", attempt=1
    )
    ctx_mod = importlib.import_module("tfc.logging.temporal.context")
    leader_outcomes: list[Any] = []

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(ctx_mod, "try_activity_info", lambda: fake_info),
        patch.object(_TASKS, "_CONTRACT_READ_LOCK_REFRESH_SECONDS", 0.01, create=True),
        patch.object(_TASKS, "_CONTRACT_READ_MAX_WAIT_SECONDS", 0.03, create=True),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
        patch.object(sandbox_mod, "read_version_contract", slow_read),
    ):
        t_leader = threading.Thread(
            target=lambda: leader_outcomes.append(
                _TASKS._read_contract("ver-fresh-refresh")
            )
        )
        t_leader.start()
        assert read_started.wait(timeout=5.0)
        # Same workflow_id retry must NOT steal the active attempt's lease.
        retry_token, retry_stopped, retry_waited = _TASKS._acquire_contract_read_lease(
            "ver-fresh-refresh"
        )
        assert retry_token is None
        assert retry_stopped is False
        assert retry_waited is True
        allow_finish.set()
        t_leader.join(timeout=5.0)

    assert len(leader_outcomes) == 1
    assert leader_outcomes[0].status == "stored"
    assert leader_outcomes[0].commit_sha == "fresh123"
    assert len(fake_cache.touch_calls) >= 1
    assert all(k == lock_key and t == 90 for k, t in fake_cache.touch_calls)
    assert fake_cache.get(lock_key) is None


def test_follower_wait_is_bounded_below_activity_timeout() -> None:
    assert (
        _TASKS._CONTRACT_READ_MAX_WAIT_SECONDS < _TASKS.READING_ACTIVITY_TIMEOUT_SECONDS
    )
    fake_cache = _InMemoryCache()
    lock_key = _TASKS._contract_read_lock_key("ver-bounded")
    fake_cache.add(lock_key, "other-owner", timeout=90)

    with (
        patch.object(_cache_module(), "cache", fake_cache),
        patch.object(_TASKS, "_CONTRACT_READ_MAX_WAIT_SECONDS", 0.03, create=True),
        patch.object(_TASKS, "_CONTRACT_READ_WAIT_POLL_SECONDS", 0.01, create=True),
    ):
        owner_token, stopped, waited = _TASKS._acquire_contract_read_lease(
            "ver-bounded"
        )

    assert owner_token is None
    assert stopped is False
    assert waited is True
    assert fake_cache.get(lock_key) == "other-owner"
