"""Unit tests verifying named suite scenario validation runs under hold_environment."""

from __future__ import annotations

import ast
import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

_SUITES_PATH = (
    Path(__file__).resolve().parents[1] / "services" / "harness_named_suites.py"
)


class _FakeHarnessError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _load_named_suites_namespace(stubs: dict[str, Any]) -> dict[str, Any]:
    src = _SUITES_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {
        "_invalid",
        "_not_found",
        "_duplicate_name",
        "_clean_name",
        "_clean_description",
        "_clean_keys",
        "_require_non_archived_scenarios",
        "create_named_suite",
        "update_named_suite",
    }
    selected: list[ast.stmt] = [
        ast.ImportFrom(
            module="__future__",
            names=[ast.alias(name="annotations", asname=None)],
            level=0,
        )
    ]
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            selected.append(node)
    mod = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(mod)
    ns: dict[str, Any] = {
        "Iterable": Any,
        "Any": Any,
        "UUID": Any,
        "HostedHarnessJob": Any,
        "NamedSuiteItem": Any,
        "MAX_NAMED_SUITES_PER_ENVIRONMENT": 100,
        "MAX_SCENARIO_KEY_LENGTH": 128,
        "MAX_SCENARIOS_PER_SUITE": 1000,
        "MAX_SUITE_DESCRIPTION_LENGTH": 500,
        "MAX_SUITE_NAME_LENGTH": 120,
        "HostedHarnessError": _FakeHarnessError,
        "transaction": SimpleNamespace(atomic=contextlib.nullcontext),
        **stubs,
    }
    exec(compile(mod, str(_SUITES_PATH), "exec"), ns)  # noqa: S102
    return ns


def test_create_named_suite_validates_scenarios_after_acquiring_environment_lock() -> (
    None
):
    call_order: list[str] = []
    archived_set: set[str] = set()
    created_suites: list[Any] = []

    def fake_hold(_env: Any) -> None:
        call_order.append("hold_environment")
        # Scenario becomes archived right before this transaction acquires the lock.
        archived_set.add("scen-archived")

    def fake_require_known(_env: Any, _keys: Any) -> None:
        call_order.append("require_known_scenarios")

    def fake_archived_keys(_env: Any, keys: Any) -> set[str]:
        call_order.append("archived_keys")
        return {k for k in keys if k in archived_set}

    class FakeSuiteModel:
        class no_workspace_objects:
            @staticmethod
            def create(**kwargs: Any) -> Any:
                created_suites.append(kwargs)
                return SimpleNamespace(**kwargs)

    ns = _load_named_suites_namespace(
        {
            "hold_environment": fake_hold,
            "require_known_scenarios": fake_require_known,
            "archived_keys": fake_archived_keys,
            "current_scenario_revisions": lambda **_kw: {},
            "HarnessNamedSuite": FakeSuiteModel,
            "HarnessNamedSuiteMember": SimpleNamespace(),
            "serialize_named_suite": lambda **_kw: {},
        }
    )

    with pytest.raises(_FakeHarnessError) as exc_info:
        ns["create_named_suite"](
            environment=SimpleNamespace(id=uuid4()),
            name="Locked Create Suite",
            scenario_keys=["scen-live", "scen-archived"],
        )

    assert exc_info.value.code == "named_suite_invalid"
    assert "scen-archived" in exc_info.value.message
    assert call_order == [
        "hold_environment",
        "require_known_scenarios",
        "archived_keys",
    ]
    assert created_suites == []


def test_update_named_suite_validates_add_keys_after_acquiring_environment_lock() -> (
    None
):
    call_order: list[str] = []
    archived_set: set[str] = set()
    created_members: list[Any] = []

    def fake_hold(_env: Any) -> None:
        call_order.append("hold_environment")
        archived_set.add("scen-archived")

    def fake_require_known(_env: Any, _keys: Any) -> None:
        call_order.append("require_known_scenarios")

    def fake_archived_keys(_env: Any, keys: Any) -> set[str]:
        call_order.append("archived_keys")
        return {k for k in keys if k in archived_set}

    class FakeMemberModel:
        class no_workspace_objects:
            @staticmethod
            def bulk_create(items: list[Any]) -> None:
                created_members.extend(items)

    ns = _load_named_suites_namespace(
        {
            "hold_environment": fake_hold,
            "require_known_scenarios": fake_require_known,
            "archived_keys": fake_archived_keys,
            "current_scenario_revisions": lambda **_kw: {},
            "HarnessNamedSuite": SimpleNamespace(),
            "HarnessNamedSuiteMember": FakeMemberModel,
            "get_named_suite": lambda **_kw: None,
            "timezone": SimpleNamespace(now=lambda: None),
        }
    )

    with pytest.raises(_FakeHarnessError) as exc_info:
        ns["update_named_suite"](
            environment=SimpleNamespace(id=uuid4()),
            suite_id=uuid4(),
            add_keys=["scen-archived"],
        )

    assert exc_info.value.code == "named_suite_invalid"
    assert "scen-archived" in exc_info.value.message
    assert call_order == [
        "hold_environment",
        "require_known_scenarios",
        "archived_keys",
    ]
    assert created_members == []
