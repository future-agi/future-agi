"""Unit tests for scaling the ClickHouse run usage read timeout with run size."""

from __future__ import annotations

import importlib.util
import sys
import types
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _ensure_futureagi_on_path() -> None:
    repo_futureagi = str(Path(__file__).resolve().parents[2])
    if repo_futureagi not in sys.path:
        sys.path.insert(0, repo_futureagi)


_ensure_futureagi_on_path()


def _has_real_django() -> bool:
    existing = sys.modules.get("django")
    if existing is not None:
        return getattr(existing, "__spec__", None) is not None
    return importlib.util.find_spec("django") is not None


def _load_run_traces_v3():
    cached = sys.modules.get("simulate.services.run_traces_v3")
    if cached is not None:
        return cached
    if _has_real_django():
        from simulate.services import run_traces_v3

        return run_traces_v3

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "django" not in sys.modules:
        _mod("django")
        _mod("django.db")
        _mod("django.db.models", Max=MagicMock())
        _mod("django.utils", timezone=SimpleNamespace(now=lambda: datetime.now(UTC)))
    else:
        if "django.db.models" not in sys.modules:
            _mod("django.db.models", Max=MagicMock())
        elif not hasattr(sys.modules["django.db.models"], "Max"):
            sys.modules["django.db.models"].Max = MagicMock()
        if "django.utils" not in sys.modules:
            _mod(
                "django.utils",
                timezone=SimpleNamespace(now=lambda: datetime.now(UTC)),
            )
    if "structlog" not in sys.modules:
        _mod("structlog", get_logger=lambda *a, **kw: MagicMock())
    if "simulate" not in sys.modules:
        _mod("simulate")
    if "simulate.models" not in sys.modules:
        _mod(
            "simulate.models",
            CallExecution=SimpleNamespace(objects=MagicMock()),
            HostedHarnessJob=SimpleNamespace(no_workspace_objects=MagicMock()),
            TestExecution=MagicMock(),
        )
    else:
        sm = sys.modules["simulate.models"]
        for attr in ("CallExecution", "HostedHarnessJob", "TestExecution"):
            if not hasattr(sm, attr):
                setattr(sm, attr, SimpleNamespace(objects=MagicMock()))
    if "simulate.models.test_execution" not in sys.modules:
        _mod(
            "simulate.models.test_execution",
            CallExecutionSnapshot=SimpleNamespace(
                objects=MagicMock(),
                RerunType=SimpleNamespace(CALL_AND_EVAL="call_and_eval"),
            ),
        )
    if "simulate.services" not in sys.modules:
        _mod("simulate.services")
    if "simulate.services.agent_setup" not in sys.modules:
        _mod(
            "simulate.services.agent_setup",
            AgentNotFound=Exception,
            launched_agent_summary=MagicMock(),
        )
    if "tracer" not in sys.modules:
        _mod("tracer")
    if "tracer.services" not in sys.modules:
        _mod("tracer.services")
    if "tracer.services.clickhouse" not in sys.modules:
        _mod("tracer.services.clickhouse")
    if "tracer.services.clickhouse.client" not in sys.modules:
        _mod(
            "tracer.services.clickhouse.client",
            CHError=Exception,
            get_clickhouse_client=MagicMock(),
        )
    if "tracer.services.clickhouse.v2" not in sys.modules:
        _mod("tracer.services.clickhouse.v2")
    if "tracer.services.clickhouse.v2.query_builders" not in sys.modules:

        class _Cols:
            def json_path(self, *args: str) -> str:
                return "job_mark"

            def __getattr__(self, name: str) -> str:
                return name.lower()

        _mod(
            "tracer.services.clickhouse.v2.query_builders",
            columns=_Cols(),
        )
    if "tracer.services.simulation_project" not in sys.modules:
        _mod(
            "tracer.services.simulation_project",
            agent_of_run=MagicMock(),
            simulation_project_of=MagicMock(),
        )
    if "tracer.utils" not in sys.modules:
        _mod("tracer.utils")
    if "tracer.utils.semantic_conventions" not in sys.modules:
        _mod(
            "tracer.utils.semantic_conventions",
            AttributeAliases=SimpleNamespace(
                COST_TOTAL=("cost.total",),
                COST_INPUT=("cost.input",),
                COST_OUTPUT=("cost.output",),
            ),
        )

    target = Path(__file__).resolve().parents[1] / "services" / "run_traces_v3.py"
    spec = importlib.util.spec_from_file_location(
        "simulate.services.run_traces_v3", target
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["simulate.services.run_traces_v3"] = module
    spec.loader.exec_module(module)
    return module


def test_run_usage_timeout_scales_with_call_count_and_caps_at_max():
    rt = _load_run_traces_v3()
    execution = SimpleNamespace()

    assert rt._run_usage_timeout_ms(execution, call_count=0) == rt.READ_TIMEOUT_MS
    assert rt._run_usage_timeout_ms(execution, call_count=50) == rt.READ_TIMEOUT_MS
    assert rt._run_usage_timeout_ms(execution, call_count=500) == 11_000
    assert (
        rt._run_usage_timeout_ms(execution, call_count=2_000)
        == rt.RUN_USAGE_MAX_TIMEOUT_MS
    )


def test_run_usage_passes_scaled_timeout_to_clickhouse_for_large_run():
    rt = _load_run_traces_v3()
    started = datetime(2026, 12, 1, 10, tzinfo=UTC)
    source = rt.RunTracesSource(
        job=SimpleNamespace(
            id=uuid.uuid4(),
            created_at=started,
            terminal_at=started + timedelta(hours=1),
        ),
        project_id=str(uuid.uuid4()),
        measured_automatically=True,
    )
    recorded_timeouts: list[int] = []

    class _FakeClient:
        def execute_read(self, query, params=None, timeout_ms=None, settings=None):
            recorded_timeouts.append(timeout_ms)
            return [], [], 0.0

    fake_qs = MagicMock()
    fake_qs.count.return_value = 600
    fake_call_execution = SimpleNamespace(
        objects=SimpleNamespace(filter=MagicMock(return_value=fake_qs))
    )

    with (
        patch.object(rt, "run_traces_source", return_value=source),
        patch.object(rt, "call_resets", return_value={}),
        patch.object(rt, "CallExecution", fake_call_execution),
        patch.object(rt, "get_clickhouse_client", return_value=_FakeClient()),
    ):
        result = rt.run_usage(SimpleNamespace(id=uuid.uuid4()))

    assert result == {}
    assert recorded_timeouts == [13_000]
    assert recorded_timeouts[0] > rt.READ_TIMEOUT_MS


def test_run_usage_uses_base_timeout_when_execution_has_no_id():
    rt = _load_run_traces_v3()
    started = datetime(2026, 12, 1, 10, tzinfo=UTC)
    source = rt.RunTracesSource(
        job=SimpleNamespace(
            id=uuid.uuid4(),
            created_at=started,
            terminal_at=started + timedelta(hours=1),
        ),
        project_id=str(uuid.uuid4()),
        measured_automatically=True,
    )
    recorded_timeouts: list[int] = []

    class _FakeClient:
        def execute_read(self, query, params=None, timeout_ms=None, settings=None):
            recorded_timeouts.append(timeout_ms)
            return [], [], 0.0

    fake_call_execution = SimpleNamespace(
        objects=SimpleNamespace(
            filter=MagicMock(side_effect=AssertionError("should not query DB"))
        )
    )

    with (
        patch.object(rt, "run_traces_source", return_value=source),
        patch.object(rt, "call_resets", return_value={}),
        patch.object(rt, "CallExecution", fake_call_execution),
        patch.object(rt, "get_clickhouse_client", return_value=_FakeClient()),
    ):
        result = rt.run_usage(SimpleNamespace())

    assert result == {}
    assert recorded_timeouts == [rt.READ_TIMEOUT_MS]
