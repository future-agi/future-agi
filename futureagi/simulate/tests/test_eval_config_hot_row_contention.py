"""Unit tests ensuring per-call eval grading avoids hot-row SimulateEvalConfig and no-op lock writes."""

from __future__ import annotations

import ast
import sys
import types
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_SIMULATE_DIR = Path(__file__).resolve().parents[1]
_TEST_EXECUTOR_PATH = _SIMULATE_DIR / "services" / "test_executor.py"
_XL_ACTIVITY_PATH = _SIMULATE_DIR / "temporal" / "activities" / "xl.py"
_TEST_EXECUTION_UTILS_PATH = _SIMULATE_DIR / "utils" / "test_execution_utils.py"


def _find_eval_config_status_writes(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "save"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "eval_config"
        ):
            hits.append((node.lineno, "eval_config.save"))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "status"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "eval_config"
                ):
                    hits.append((node.lineno, "eval_config.status"))
    return hits


def _load_accrue_run_eval_cost(extra_ns: dict[str, Any]):
    source = _TEST_EXECUTION_UTILS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_TEST_EXECUTION_UTILS_PATH))
    selected: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accrue_run_eval_cost"
    ]
    assert len(selected) == 1
    ns: dict[str, Any] = dict(extra_ns)
    exec(
        compile(
            ast.Module(body=selected, type_ignores=[]),
            str(_TEST_EXECUTION_UTILS_PATH),
            "exec",
        ),
        ns,
    )
    return ns["accrue_run_eval_cost"]


def test_test_executor_per_call_eval_never_saves_shared_eval_config_status() -> None:
    assert _find_eval_config_status_writes(_TEST_EXECUTOR_PATH) == []


def test_xl_activity_per_call_eval_never_saves_shared_eval_config_status() -> None:
    assert _find_eval_config_status_writes(_XL_ACTIVITY_PATH) == []


def test_accrue_run_eval_cost_skips_db_lock_when_credits_non_positive() -> None:
    atomic_calls: list[int] = []

    @contextmanager
    def _atomic():
        atomic_calls.append(1)
        yield

    hosted_mgr = MagicMock()
    logger_mock = MagicMock()
    fn = _load_accrue_run_eval_cost(
        {
            "Decimal": Decimal,
            "transaction": SimpleNamespace(atomic=_atomic),
            "timezone": SimpleNamespace(now=lambda: "now"),
            "HostedHarnessJob": SimpleNamespace(_base_manager=hosted_mgr),
            "F": lambda _x: Decimal("0"),
            "Case": lambda *a, **kw: None,
            "When": lambda *a, **kw: None,
            "Value": lambda x: x,
            "DateTimeField": lambda: None,
            "logger": logger_mock,
        }
    )

    for credits in (0, None, -5, Decimal("0.00001")):
        fn("exec-1", credits)

    assert atomic_calls == []
    hosted_mgr.filter.assert_not_called()
    logger_mock.exception.assert_not_called()


def test_accrue_run_eval_cost_skips_test_execution_lock_when_cloud_billing_inactive_and_no_budget() -> (
    None
):
    select_for_update_calls: list[int] = []
    saved_fields: list[list[str]] = []
    budget_exists = False

    class _ExecutionRow:
        def __init__(self) -> None:
            self.id = "exec-1"
            self.execution_metadata: dict[str, Any] = {}

        def save(self, *, update_fields: list[str]) -> None:
            saved_fields.append(update_fields)

    execution_row = _ExecutionRow()

    @contextmanager
    def _atomic():
        yield

    class _HostedQS:
        def update(self, **_kw):
            return 0

    class _ExecQS:
        def select_for_update(self):
            select_for_update_calls.append(1)
            return self

        def filter(self, **_kw):
            return self

        def exists(self):
            return budget_exists

        def first(self):
            return execution_row

    stub_names = (
        "simulate",
        "simulate.models",
        "simulate.models.test_execution",
        "simulate.services",
        "simulate.services.harness_usage",
    )
    prev_mods = {name: sys.modules.get(name) for name in stub_names}
    sim_pkg = types.ModuleType("simulate")
    sim_pkg.__path__ = []
    models_pkg = types.ModuleType("simulate.models")
    models_pkg.__path__ = []
    services_pkg = types.ModuleType("simulate.services")
    services_pkg.__path__ = []
    te_mod = types.ModuleType("simulate.models.test_execution")
    te_mod.TestExecution = SimpleNamespace(no_workspace_objects=_ExecQS())  # type: ignore[attr-defined]
    hu_mod = types.ModuleType("simulate.services.harness_usage")
    hu_mod.NATIVE_RUN_BUDGET_KEY = "run_budget"  # type: ignore[attr-defined]
    hu_mod.is_cloud_billing_active = lambda: False  # type: ignore[attr-defined]
    sys.modules["simulate"] = sim_pkg
    sys.modules["simulate.models"] = models_pkg
    sys.modules["simulate.services"] = services_pkg
    sys.modules["simulate.models.test_execution"] = te_mod
    sys.modules["simulate.services.harness_usage"] = hu_mod
    logger_mock = MagicMock()
    try:
        fn = _load_accrue_run_eval_cost(
            {
                "Decimal": Decimal,
                "transaction": SimpleNamespace(atomic=_atomic),
                "timezone": SimpleNamespace(now=lambda: "now"),
                "HostedHarnessJob": SimpleNamespace(
                    _base_manager=SimpleNamespace(filter=lambda **_kw: _HostedQS())
                ),
                "F": lambda _x: Decimal("0"),
                "Case": lambda *a, **kw: None,
                "When": lambda *a, **kw: None,
                "Value": lambda x: x,
                "DateTimeField": lambda: None,
                "logger": logger_mock,
            }
        )

        # Case 1: cloud billing inactive & no existing native budget -> skip select_for_update!
        budget_exists = False
        execution_row.execution_metadata = {}
        fn("exec-1", 10)
        assert select_for_update_calls == []
        assert saved_fields == []
        logger_mock.exception.assert_not_called()

        # Case 2: cloud billing inactive BUT native budget already exists -> lock & accrue!
        budget_exists = True
        execution_row.execution_metadata = {"run_budget": {"eval_cost_usd": "1.0000"}}
        fn("exec-1", 10)
        assert len(select_for_update_calls) == 1
        assert saved_fields == [["execution_metadata", "updated_at"]]
        assert (
            execution_row.execution_metadata["run_budget"]["eval_cost_usd"] == "1.1000"
        )
        logger_mock.exception.assert_not_called()
    finally:
        for name, mod in prev_mods.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
