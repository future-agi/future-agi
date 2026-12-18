"""Unit tests for bounded Temporal payloads and paged call launch in TestExecutionWorkflow."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_FUTUREAGI_ROOT = Path(__file__).resolve().parents[2]
if str(_FUTUREAGI_ROOT) not in sys.path:
    sys.path.insert(0, str(_FUTUREAGI_ROOT))


def _ensure_django_stubs() -> None:
    """Install minimal Django/model stubs when running standalone without Django installed."""
    try:
        import django  # noqa: F401

        return
    except ImportError:
        pass
    if "simulate.models.test_execution" in sys.modules:
        return

    django_db = types.ModuleType("django.db")
    django_db.close_old_connections = lambda: None  # type: ignore[attr-defined]
    django_db.transaction = SimpleNamespace()  # type: ignore[attr-defined]
    django_pkg = types.ModuleType("django")
    django_pkg.__path__ = []  # type: ignore[attr-defined]
    django_utils = types.ModuleType("django.utils")
    django_utils.timezone = SimpleNamespace()  # type: ignore[attr-defined]
    sys.modules.setdefault("django", django_pkg)
    sys.modules.setdefault("django.db", django_db)
    sys.modules.setdefault("django.utils", django_utils)

    sim_models = types.ModuleType("simulate.models")
    te_mod = types.ModuleType("simulate.models.test_execution")

    class _ExecutionStatus:
        EVALUATING = "EVALUATING"
        COMPLETED = "COMPLETED"
        FAILED = "FAILED"
        CANCELLED = "CANCELLED"

    class _CallStatus:
        PENDING = "PENDING"
        ONGOING = "ONGOING"
        COMPLETED = "COMPLETED"
        FAILED = "FAILED"

    class _TestExecution:
        ExecutionStatus = _ExecutionStatus

    class _CallExecution:
        CallStatus = _CallStatus
        objects: Any = None

    te_mod.TestExecution = _TestExecution  # type: ignore[attr-defined]
    te_mod.CallExecution = _CallExecution  # type: ignore[attr-defined]
    sim_models.TestExecution = _TestExecution  # type: ignore[attr-defined]
    sim_models.CallExecution = _CallExecution  # type: ignore[attr-defined]
    sys.modules.setdefault("simulate.models", sim_models)
    sys.modules["simulate.models.test_execution"] = te_mod

    tracer_models = types.ModuleType("tracer.models")
    obs_mod = types.ModuleType("tracer.models.observability_provider")

    class _ProviderChoicesMeta(type):
        def __getattr__(cls, name: str) -> Any:
            return SimpleNamespace(value=name.lower())

    class _ProviderChoices(metaclass=_ProviderChoicesMeta):
        pass

    obs_mod.ProviderChoices = _ProviderChoices  # type: ignore[attr-defined]
    sys.modules.setdefault("tracer", types.ModuleType("tracer"))
    sys.modules.setdefault("tracer.models", tracer_models)
    sys.modules.setdefault("tracer.models.observability_provider", obs_mod)
    call_rerun_mod = types.ModuleType("simulate.services.call_rerun")
    call_rerun_mod.has_active_eval_only_claim = lambda *a, **k: False  # type: ignore[attr-defined]
    sim_services = types.ModuleType("simulate.services")
    sim_services.__path__ = []  # type: ignore[attr-defined]
    sys.modules.setdefault("simulate.services", sim_services)
    sys.modules.setdefault("simulate.services.call_rerun", call_rerun_mod)
    rerun_mod = types.ModuleType("simulate.temporal.activities.rerun")
    rerun_mod._current_activity_context = lambda: {}  # type: ignore[attr-defined]
    sys.modules.setdefault("simulate.temporal.activities.rerun", rerun_mod)


_ensure_django_stubs()

from simulate.temporal.constants import MAX_CALLS_PER_ORCHESTRATOR  # noqa: E402
from simulate.temporal.types.activities import (  # noqa: E402
    CreateCallRecordsInput,
    CreateCallRecordsOutput,
    GetUnlaunchedCallsInput,
    GetUnlaunchedCallsOutput,
    SetupTestInput,
    SetupTestOutput,
)
from simulate.temporal.types.test_execution import (  # noqa: E402
    TestExecutionInput,
    TestExecutionState,
)


class _FakeQuerySet:
    def __init__(self, ids: list[str]) -> None:
        self._ids = list(ids)

    def filter(self, **kwargs: Any) -> _FakeQuerySet:
        after = kwargs.get("id__gt")
        if after is not None:
            return _FakeQuerySet([cid for cid in self._ids if cid > after])
        return _FakeQuerySet(self._ids)

    def order_by(self, _field: str) -> _FakeQuerySet:
        return _FakeQuerySet(sorted(self._ids))

    def values_list(self, _field: str, flat: bool = False) -> _FakeQuerySet:
        del flat
        return _FakeQuerySet(self._ids)

    def __getitem__(self, item: slice) -> _FakeQuerySet:
        return _FakeQuerySet(self._ids[item])

    def __aiter__(self) -> _FakeQuerySet:
        self._iter = iter(self._ids)
        return self

    async def __anext__(self) -> str:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


def test_get_unlaunched_call_ids_caps_page_at_max_calls_per_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_unlaunched_call_ids clamps limit to MAX_CALLS_PER_ORCHESTRATOR and pages via cursor."""
    from simulate.models.test_execution import CallExecution
    from simulate.temporal.activities import test_execution as te_act

    all_ids = [f"call-{i:05d}" for i in range(1200)]

    class _FakeManager:
        def filter(self, **_kwargs: Any) -> _FakeQuerySet:
            return _FakeQuerySet(all_ids)

    monkeypatch.setattr(CallExecution, "objects", _FakeManager(), raising=False)
    monkeypatch.setattr(te_act, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        te_act.activity,
        "logger",
        SimpleNamespace(
            info=lambda *a, **k: None,
            error=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        ),
    )

    collected: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        out = asyncio.run(
            te_act.get_unlaunched_call_ids(
                GetUnlaunchedCallsInput(
                    test_execution_id="exec-1",
                    after_call_id=cursor,
                    limit=10_000,
                )
            )
        )
        pages += 1
        assert len(out.call_ids) <= MAX_CALLS_PER_ORCHESTRATOR
        collected.extend(out.call_ids)
        cursor = out.next_after_call_id
        if not out.has_more:
            break

    assert pages == 3
    assert collected == all_ids


def test_workflow_pages_calls_by_test_execution_id_without_full_id_list_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TestExecutionWorkflow keeps setup/create/page payloads bounded by MAX_CALLS_PER_ORCHESTRATOR."""
    from simulate.temporal.workflows import test_execution_workflow as tew

    all_ids = [f"call-{i:05d}" for i in range(1200)]
    activity_calls: list[tuple[str, Any]] = []
    launched: list[str] = []

    async def _fake_execute_activity(name: str, arg: Any = None, **_kwargs: Any) -> Any:
        activity_calls.append((name, arg))
        if name == "setup_test_execution":
            assert arg.include_row_ids is False
            return SetupTestOutput(
                success=True,
                scenarios=[{"id": "scen-1", "row_ids": [], "row_count": len(all_ids)}],
                workspace_id="ws-1",
            )
        if name == "create_call_execution_records":
            assert arg.return_call_ids is False
            return CreateCallRecordsOutput(call_ids=[], total_created=len(all_ids))
        if name == "get_unlaunched_call_ids":
            assert arg.limit == MAX_CALLS_PER_ORCHESTRATOR
            remaining = [
                cid
                for cid in all_ids
                if arg.after_call_id is None or cid > arg.after_call_id
            ]
            page = remaining[: arg.limit]
            has_more = len(remaining) > arg.limit
            return GetUnlaunchedCallsOutput(
                call_ids=page,
                has_more=has_more,
                next_after_call_id=page[-1] if page else arg.after_call_id,
            )
        return None

    async def _fake_sleep(_seconds: float) -> None:
        return None

    wf = tew.TestExecutionWorkflow()

    async def _fake_launch_batch(_input: TestExecutionInput, batch: list[str]) -> int:
        launched.extend(batch)
        wf._analyzing_calls += len(batch)
        wf._completed_calls += len(batch)
        return len(batch)

    monkeypatch.setattr(tew, "CONTINUE_AS_NEW_THRESHOLD", 10_000)
    monkeypatch.setattr(tew.workflow, "patched", lambda _patch_id: True)
    monkeypatch.setattr(tew.workflow, "execute_activity", _fake_execute_activity)
    monkeypatch.setattr(tew.workflow, "sleep", _fake_sleep)
    monkeypatch.setattr(
        tew.workflow,
        "logger",
        SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ),
    )
    monkeypatch.setattr(wf, "_launch_batch", _fake_launch_batch)

    result = asyncio.run(
        wf.run(
            TestExecutionInput(
                test_execution_id="exec-50k",
                run_test_id="rt-1",
                org_id="org-1",
                scenario_ids=["scen-1"],
            )
        )
    )
    assert result.status == "COMPLETED"
    assert launched == all_ids
    page_calls = [
        arg for name, arg in activity_calls if name == "get_unlaunched_call_ids"
    ]
    assert len(page_calls) == 3
    assert all(arg.limit == MAX_CALLS_PER_ORCHESTRATOR for arg in page_calls)


def test_legacy_input_output_and_state_shapes_remain_backward_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dataclass defaults and unpatched workflow replay preserve legacy behavior for rolling deploys."""
    from simulate.temporal.workflows import test_execution_workflow as tew

    setup_in = SetupTestInput(
        test_execution_id="e1", run_test_id="r1", scenario_ids=["s1"]
    )
    assert setup_in.include_row_ids is True

    create_in = CreateCallRecordsInput(test_execution_id="e1", scenarios=[])
    assert create_in.return_call_ids is True

    unlaunched_in = GetUnlaunchedCallsInput(test_execution_id="e1")
    assert unlaunched_in.after_call_id is None
    assert unlaunched_in.limit is None

    unlaunched_out = GetUnlaunchedCallsOutput(call_ids=["c1"])
    assert unlaunched_out.has_more is False
    assert unlaunched_out.next_after_call_id is None

    state = TestExecutionState(
        status="LAUNCHING",
        total_calls=2,
        completed_calls=0,
        failed_calls=0,
        launched_calls=0,
    )
    assert state.paged_launch is False
    assert state.last_fetched_call_id is None
    assert state.has_more_calls is False

    activity_calls: list[tuple[str, Any]] = []
    launched: list[str] = []

    async def _fake_execute_activity(name: str, arg: Any = None, **_kwargs: Any) -> Any:
        activity_calls.append((name, arg))
        if name == "setup_test_execution":
            assert arg.include_row_ids is True
            return SetupTestOutput(
                success=True,
                scenarios=[{"id": "s1", "row_ids": ["r1", "r2"]}],
                workspace_id="ws-1",
            )
        if name == "create_call_execution_records":
            assert arg.return_call_ids is True
            return CreateCallRecordsOutput(call_ids=["c1", "c2"], total_created=2)
        return None

    wf = tew.TestExecutionWorkflow()

    async def _fake_launch_batch(_input: TestExecutionInput, batch: list[str]) -> int:
        launched.extend(batch)
        wf._analyzing_calls += len(batch)
        wf._completed_calls += len(batch)
        return len(batch)

    monkeypatch.setattr(tew.workflow, "patched", lambda _patch_id: False)
    monkeypatch.setattr(tew.workflow, "execute_activity", _fake_execute_activity)
    monkeypatch.setattr(
        tew.workflow,
        "logger",
        SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ),
    )
    monkeypatch.setattr(wf, "_launch_batch", _fake_launch_batch)

    result = asyncio.run(
        wf.run(
            TestExecutionInput(
                test_execution_id="e1",
                run_test_id="r1",
                org_id="org-1",
                scenario_ids=["s1"],
            )
        )
    )
    assert result.status == "COMPLETED"
    assert launched == ["c1", "c2"]
    assert not any(name == "get_unlaunched_call_ids" for name, _ in activity_calls)
