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


def _is_eval_config_attr(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == attr
        and isinstance(node.value, ast.Name)
        and node.value.id == "eval_config"
    )


def _status_type_member(node: ast.AST) -> str | None:
    if (
        isinstance(node, ast.Attribute)
        and node.attr == "value"
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "StatusType"
    ):
        return node.value.attr
    return None


def _is_getattr_eval_config_status(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) == 3
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "eval_config"
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "status"
        and isinstance(node.args[2], ast.Constant)
        and node.args[2].value is None
        and not node.keywords
    )


def _guarded_status_member(node: ast.If) -> str | None:
    test = node.test
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.NotEq)
        and len(test.comparators) == 1
    ):
        return None
    if not _is_getattr_eval_config_status(test.left):
        return None
    return _status_type_member(test.comparators[0])


def _extract_update_fields(call: ast.Call) -> list[str] | None:
    for kw in call.keywords:
        if kw.arg == "update_fields" and isinstance(kw.value, (ast.List, ast.Tuple)):
            fields: list[str] = []
            for elt in kw.value.elts:
                if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                    return None
                fields.append(elt.value)
            return fields
    return None


def _helper_status_member(node: ast.Call) -> str | None:
    if not (
        isinstance(node.func, ast.Name)
        and node.func.id == "update_eval_config_status_if_changed"
        and len(node.args) == 2
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id == "eval_config"
        and not node.keywords
    ):
        return None
    return _status_type_member(node.args[1])


def _inspect_eval_config_writes(
    path: Path,
) -> tuple[list[int], list[int], dict[str, list[ast.If | ast.Call]]]:
    """Return (unguarded_lines, bad_update_fields_lines, guarded_nodes_by_member)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent

    def _enclosing_status_guard(node: ast.AST) -> tuple[ast.If, str] | None:
        cur: ast.AST | None = node
        while cur is not None:
            parent = parent_map.get(cur)
            if isinstance(parent, ast.If):
                member = _guarded_status_member(parent)
                if member is not None and cur in parent.body:
                    return parent, member
            cur = parent
        return None

    unguarded: list[int] = []
    bad_update_fields: list[int] = []
    guarded_nodes: dict[str, list[ast.If | ast.Call]] = {"COMPLETED": [], "FAILED": []}

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            helper_member = _helper_status_member(node)
            if helper_member is not None:
                guarded_nodes.setdefault(helper_member, []).append(node)
            elif _is_eval_config_attr(node.func, "save"):
                guard = _enclosing_status_guard(node)
                if guard is None:
                    unguarded.append(node.lineno)
                elif _extract_update_fields(node) != ["status", "updated_at"]:
                    bad_update_fields.append(node.lineno)
                else:
                    if_node, member = guard
                    guarded_nodes.setdefault(member, []).append(if_node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if _is_eval_config_attr(target, "status"):
                    guard = _enclosing_status_guard(node)
                    if guard is None or _status_type_member(node.value) != guard[1]:
                        unguarded.append(node.lineno)

    return unguarded, bad_update_fields, guarded_nodes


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


def test_test_executor_per_call_eval_guards_all_eval_config_status_writes() -> None:
    unguarded, bad_fields, guarded = _inspect_eval_config_writes(_TEST_EXECUTOR_PATH)
    assert unguarded == []
    assert bad_fields == []
    assert len(guarded["COMPLETED"]) == 1
    assert len(guarded["FAILED"]) == 1


def test_xl_activity_per_call_eval_guards_all_eval_config_status_writes() -> None:
    unguarded, bad_fields, guarded = _inspect_eval_config_writes(_XL_ACTIVITY_PATH)
    assert unguarded == []
    assert bad_fields == []
    assert len(guarded["COMPLETED"]) == 1
    assert len(guarded["FAILED"]) == 2


def test_guarded_eval_config_status_writes_handle_transitions_noop_and_missing_attr() -> (
    None
):
    status_type = SimpleNamespace(
        QUEUED=SimpleNamespace(value="Queued"),
        COMPLETED=SimpleNamespace(value="Completed"),
        FAILED=SimpleNamespace(value="Failed"),
    )

    for path in (_TEST_EXECUTOR_PATH, _XL_ACTIVITY_PATH):
        unguarded, bad_fields, guarded = _inspect_eval_config_writes(path)
        assert unguarded == []
        assert bad_fields == []
        for member, target_value in (("COMPLETED", "Completed"), ("FAILED", "Failed")):
            assert guarded[member], f"missing {member} guard in {path.name}"
            from simulate.services.scoring_status import (
                update_eval_config_status_if_changed,
            )

            for guarded_node in guarded[member]:
                stmt = (
                    ast.Expr(value=guarded_node)
                    if isinstance(guarded_node, ast.Call)
                    else guarded_node
                )
                code = compile(
                    ast.fix_missing_locations(ast.Module(body=[stmt], type_ignores=[])),
                    str(path),
                    "exec",
                )
                base_ns = {
                    "StatusType": status_type,
                    "update_eval_config_status_if_changed": (
                        update_eval_config_status_if_changed
                    ),
                }

                # 1. Initial transition from Queued -> target writes once.
                queued_cfg = SimpleNamespace(status="Queued", save=MagicMock())
                exec(code, {**base_ns, "eval_config": queued_cfg})
                assert queued_cfg.status == target_value
                queued_cfg.save.assert_called_once_with(
                    update_fields=["status", "updated_at"]
                )

                # 2. Already in target status -> zero DB writes on subsequent calls.
                already_cfg = SimpleNamespace(status=target_value, save=MagicMock())
                exec(code, {**base_ns, "eval_config": already_cfg})
                assert already_cfg.status == target_value
                already_cfg.save.assert_not_called()

                # 3. Stub without a .status attribute -> does not raise AttributeError.
                stub_cfg = SimpleNamespace(save=MagicMock())
                exec(code, {**base_ns, "eval_config": stub_cfg})
                assert stub_cfg.status == target_value
                stub_cfg.save.assert_called_once_with(
                    update_fields=["status", "updated_at"]
                )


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
