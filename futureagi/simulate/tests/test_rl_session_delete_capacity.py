"""Unit tests for async RL session close deletion, concurrent sweep, and capacity grace."""

from __future__ import annotations

import ast
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_SERVICE_PATH = Path(__file__).resolve().parents[1] / "services" / "rl_sessions.py"
_TASKS_PATH = Path(__file__).resolve().parents[1] / "tasks" / "rl_sessions.py"


def _extract_functions(
    path: Path, names: set[str], extra_ns: dict[str, Any]
) -> dict[str, Any]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    selected: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    ns: dict[str, Any] = dict(extra_ns)
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, str(path), "exec"), ns)
    return ns


def test_close_session_dispatches_async_sandbox_delete_and_fails_open():
    dispatched: list[tuple[list[str], str]] = []
    warnings: list[tuple[str, dict[str, Any]]] = []
    updated: list[dict[str, Any]] = []
    revoked_ephemeral: list[str] = []
    revoked_metering: list[Any] = []
    evicted: list[tuple[str, int]] = []

    class _FakeQS:
        def filter(self, **_kw):
            return self

        def update(self, **kw):
            updated.append(kw)
            return 1

    class _Policy:
        USE_EXISTING = "USE_EXISTING"

    class _Task:
        def __init__(self, *, fail: bool = False):
            self.fail = fail

        def apply_async(self, *, args, task_id, id_conflict_policy):
            if self.fail:
                raise RuntimeError("temporal unavailable")
            dispatched.append((args, task_id))

    def _run_with_task(task_obj, provider_ref="sb-1"):
        prev_temporal = sys.modules.get("temporalio.common")
        prev_tasks = sys.modules.get("simulate.tasks.rl_sessions")
        prev_ephem = sys.modules.get("simulate.services.sandbox_ephemeral_key")
        t_mod = types.ModuleType("temporalio.common")
        t_mod.WorkflowIDConflictPolicy = _Policy
        tasks_mod = types.ModuleType("simulate.tasks.rl_sessions")
        tasks_mod.delete_rl_session_sandbox = task_obj
        ephem_mod = types.ModuleType("simulate.services.sandbox_ephemeral_key")
        ephem_mod.revoke_ephemeral_sandbox_key = revoked_ephemeral.append
        sys.modules["temporalio.common"] = t_mod
        sys.modules["simulate.tasks.rl_sessions"] = tasks_mod
        sys.modules["simulate.services.sandbox_ephemeral_key"] = ephem_mod
        try:
            ns = _extract_functions(
                _SERVICE_PATH,
                {"_schedule_sandbox_delete", "close_session", "_drop_preview"},
                {
                    "invalidate_sandbox_preview": lambda ref, port: evicted.append(
                        (ref, port)
                    ),
                    "SANDBOX_PORT": 8080,
                    "RlSession": SimpleNamespace(
                        State=SimpleNamespace(CLOSED="closed"),
                        no_workspace_objects=_FakeQS(),
                    ),
                    "_LIVE": ("starting", "ready"),
                    "_PREVIEWS": {"sb-1": "preview"},
                    "timezone": SimpleNamespace(
                        now=lambda: datetime(2026, 12, 18, tzinfo=UTC)
                    ),
                    "_revoke_metering_key": revoked_metering.append,
                    "emit_interrupted_usage": lambda _s: None,
                    "logger": SimpleNamespace(
                        warning=lambda event, **kw: warnings.append((event, kw))
                    ),
                },
            )
            session = SimpleNamespace(
                id="sess-42", provider_ref=provider_ref, finished_at=None
            )
            ns["close_session"](session)
        finally:
            if prev_temporal is None:
                sys.modules.pop("temporalio.common", None)
            else:
                sys.modules["temporalio.common"] = prev_temporal
            if prev_tasks is None:
                sys.modules.pop("simulate.tasks.rl_sessions", None)
            else:
                sys.modules["simulate.tasks.rl_sessions"] = prev_tasks
            if prev_ephem is None:
                sys.modules.pop("simulate.services.sandbox_ephemeral_key", None)
            else:
                sys.modules["simulate.services.sandbox_ephemeral_key"] = prev_ephem

    _run_with_task(_Task(fail=False), provider_ref="sb-1")
    assert dispatched == [(["sess-42"], "rl-session-delete-sess-42")]
    assert evicted == [("sb-1", 8080)]
    assert revoked_ephemeral == ["rl-session-sess-42"]
    assert revoked_metering == ["sess-42"]

    _run_with_task(_Task(fail=True), provider_ref="sb-1")
    assert any(ev == "rl_session_delete_schedule_failed" for ev, _ in warnings)


def test_sweep_sessions_deletes_multiple_sandboxes_concurrently_with_wait_false():
    in_flight = 0
    max_in_flight = 0
    wait_flags: list[bool] = []
    finalized: list[str] = []
    evicted: list[str] = []
    lock = threading.Lock()

    class _Provider:
        def get(self, ref, request_timeout=15):
            return ref

        def delete(self, sandbox, timeout=120, wait=True):
            nonlocal in_flight, max_in_flight
            with lock:
                wait_flags.append(wait)
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            time.sleep(0.05)
            with lock:
                in_flight -= 1
            return True

    sessions = [
        SimpleNamespace(
            id=f"sess-{i}",
            provider_ref=f"sb-{i}",
            sandbox_deleted_at=None,
        )
        for i in range(4)
    ]

    class _FakeManager:
        def filter(self, *_args, **kw):
            if "id__in" in kw:
                return list(sessions)
            return self

        def exclude(self, *_args, **_kw):
            return self

        def order_by(self, *_args):
            return self

        def values_list(self, *_args, **_kw):
            return [s.id for s in sessions]

        def __getitem__(self, _key):
            return []

    sentinel_delete = object()
    ns = _extract_functions(
        _SERVICE_PATH,
        {"_provider_delete_sandbox", "sweep_sessions", "_drop_preview"},
        {
            "invalidate_sandbox_preview": lambda ref, _port: evicted.append(ref),
            "SANDBOX_PORT": 8080,
            "Any": Any,
            "ThreadPoolExecutor": ThreadPoolExecutor,
            "RlSession": SimpleNamespace(
                State=SimpleNamespace(CLOSED="closed", EXPIRED="expired"),
                no_workspace_objects=_FakeManager(),
            ),
            "F": lambda name: SimpleNamespace(asc=lambda **_kw: name),
            "Q": type(
                "_FakeQ",
                (),
                {
                    "__init__": lambda self, **_kw: None,
                    "__or__": lambda self, other: self,
                    "__and__": lambda self, other: self,
                    "__invert__": lambda self: self,
                },
            ),
            "_SERVER_PLATFORM_CANCEL_REASONS": (),
            "emit_interrupted_usage": lambda _s: None,
            "_TERMINAL": ("closed", "expired", "failed"),
            "_SWEEP_BATCH": 50,
            "_SWEEP_DELETE_WORKERS": 4,
            "_PREVIEWS": {},
            "_end_lapsed": lambda _now: (0, 0),
            "cancel_sessions": lambda _qs, _reason: 0,
            "timezone": SimpleNamespace(now=lambda: datetime(2026, 12, 18, tzinfo=UTC)),
            "rl_gateway_metering": SimpleNamespace(
                revoke_ended_session_keys=lambda _t: (0, 0)
            ),
            "_revoke_ended_rl_ephemeral_gateway_keys": lambda: None,
            "hosted_sandbox": SimpleNamespace(get_sandbox_provider=lambda: _Provider()),
            "SandboxNotFoundError": KeyError,
            "_delete_sandbox": sentinel_delete,
            "_DEFAULT_DELETE_SANDBOX": sentinel_delete,
            "_finalize_deleted_sandbox": lambda s: finalized.append(s.id),
            "logger": SimpleNamespace(exception=lambda *_a, **_kw: None),
        },
    )

    counts = ns["sweep_sessions"]()
    assert counts["sandboxes_deleted"] == 4
    assert counts["delete_failures"] == 0
    assert wait_flags == [False, False, False, False]
    assert max_in_flight >= 2
    assert set(finalized) == {f"sess-{i}" for i in range(4)}
    assert sorted(evicted) == [f"sb-{i}" for i in range(4)]


def test_capacity_grace_window_query_excludes_stale_delete_tried_terminal_sessions():
    source = _SERVICE_PATH.read_text(encoding="utf-8")
    assert "DELETE_CAPACITY_GRACE_SECONDS = 300" in source
    assert "RL_DELETE_CAPACITY_GRACE_SECONDS" in source
    assert "Q(sandbox_delete_tried_at__isnull=True)" in source
    assert "Q(ended_at__gt=delete_grace_cutoff)" in source

    tasks_src = _TASKS_PATH.read_text(encoding="utf-8")
    assert '"delete_rl_session_sandbox"' in tasks_src
    assert "def delete_rl_session_sandbox(session_id: str) -> bool:" in tasks_src


def test_sweep_single_session_delete_failure_updates_retry_timestamp():
    updated_ids: list[str] = []

    class _FakeManager:
        def __init__(self) -> None:
            self._last_id: str | None = None

        def filter(self, *_args, **kw):
            self._last_id = kw.get("id")
            return self

        def exclude(self, *_args, **_kw):
            return self

        def order_by(self, *_args):
            return self

        def values_list(self, *_args, **_kw):
            return ["sess-single"]

        def update(self, **kw):
            if "sandbox_delete_tried_at" in kw and self._last_id is not None:
                updated_ids.append(self._last_id)
            return 1

        def __getitem__(self, _key):
            return []

    sentinel_delete = object()
    ns = _extract_functions(
        _SERVICE_PATH,
        {"sweep_sessions"},
        {
            "RlSession": SimpleNamespace(
                State=SimpleNamespace(CLOSED="closed", EXPIRED="expired"),
                no_workspace_objects=_FakeManager(),
            ),
            "F": lambda name: SimpleNamespace(asc=lambda **_kw: name),
            "Q": type(
                "_FakeQ",
                (),
                {
                    "__init__": lambda self, **_kw: None,
                    "__or__": lambda self, other: self,
                    "__and__": lambda self, other: self,
                    "__invert__": lambda self: self,
                },
            ),
            "_TERMINAL": ("closed", "expired", "failed"),
            "_SWEEP_BATCH": 50,
            "_SERVER_PLATFORM_CANCEL_REASONS": (),
            "emit_interrupted_usage": lambda _s: None,
            "_end_lapsed": lambda _now: (0, 0),
            "cancel_sessions": lambda _qs, _reason: 0,
            "timezone": SimpleNamespace(now=lambda: datetime(2026, 12, 18, tzinfo=UTC)),
            "rl_gateway_metering": SimpleNamespace(
                revoke_ended_session_keys=lambda _t: (0, 0)
            ),
            "_revoke_ended_rl_ephemeral_gateway_keys": lambda: None,
            "_delete_sandbox": lambda _sid, **_kw: False,
            "_DEFAULT_DELETE_SANDBOX": sentinel_delete,
        },
    )

    counts = ns["sweep_sessions"]()
    assert counts["sandboxes_deleted"] == 0
    assert counts["delete_failures"] == 1
    assert updated_ids == ["sess-single"]


def test_delete_session_sandbox_fetches_episode_log_before_deleting_sandbox():
    calls: list[tuple[Any, dict[str, Any]]] = []
    updated: list[dict[str, Any]] = []

    class _FakeQS:
        def filter(self, **_kw):
            return self

        def update(self, **kw):
            updated.append(kw)
            return 1

    ns = _extract_functions(
        _SERVICE_PATH,
        {"delete_session_sandbox"},
        {
            "_delete_sandbox": lambda sid, **kw: calls.append((sid, kw)) or True,
            "RlSession": SimpleNamespace(no_workspace_objects=_FakeQS()),
            "timezone": SimpleNamespace(now=lambda: datetime(2026, 12, 18, tzinfo=UTC)),
        },
    )

    assert ns["delete_session_sandbox"]("sess-log-1") is True
    assert calls == [("sess-log-1", {"fetch_log": True, "wait": False})]
    assert updated == []
