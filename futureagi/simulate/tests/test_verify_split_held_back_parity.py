"""Behavioral unit tests for held-back parity in compute_verify_split."""

from __future__ import annotations

import ast
import importlib
import types
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

_REPO_ROOT = Path(__file__).resolve().parents[2]
_VERIFY_SELECTOR_PATH = _REPO_ROOT / "simulate" / "selectors" / "agent_fix_verify.py"


@dataclass(frozen=True)
class _StubScenarioResult:
    key: str
    trial_outcomes: tuple[bool, ...]
    failing_sub_goals: list[str]


@dataclass(frozen=True)
class _StubHeldBack:
    suite_version_id: UUID
    scenario_keys: tuple[str, ...]
    seen_keys: tuple[str, ...]
    read_keys: tuple[str, ...] = ()
    locked_version_id: UUID | None = None


@dataclass(frozen=True)
class _StubSplitHistory:
    carried: frozenset[str] = frozenset()
    searched: frozenset[str] = frozenset()


class _StubVerifySplit(NamedTuple):
    total_count: int
    target_keys: list[str]
    held_back_keys: list[str]
    protected_keys: list[str]
    failing_sub_goals: list[str]
    locked_version_id: UUID | None
    flaky_only: bool = False


def _stub_majority_passed(outcomes: tuple[bool, ...]) -> bool:
    return bool(outcomes) and sum(1 for item in outcomes if item) > len(outcomes) / 2


def _run_compute_verify_split(
    source_run: Any,
    *,
    ran: list[_StubScenarioResult],
    locked_version: Any = None,
    preview_held_back_val: Any = None,
    split_history: _StubSplitHistory | None = None,
    held_back_keys_fn: Any = None,
    pick_held_back_fn: Any = None,
    min_failing_cases: int = 4,
) -> tuple[Any, dict[str, MagicMock]]:
    history = split_history or _StubSplitHistory()
    mocks: dict[str, MagicMock] = {
        "scenario_results": MagicMock(return_value=ran),
        "run_locked_version": MagicMock(return_value=locked_version),
        "preview_held_back": MagicMock(return_value=preview_held_back_val),
        "environment_split_history": MagicMock(return_value=history),
        "held_back_keys": MagicMock(
            side_effect=held_back_keys_fn
            if held_back_keys_fn
            else lambda *_a, **_kw: []
        ),
        "pick_held_back": MagicMock(
            side_effect=pick_held_back_fn
            if pick_held_back_fn
            else lambda *_a, **_kw: []
        ),
        "split_seed": MagicMock(side_effect=lambda run: f"env:{run.environment_id}"),
        "split_held_back": MagicMock(return_value=[]),
    }

    with suppress(Exception):
        from django.conf import settings

        if settings.configured:
            mod = importlib.import_module("simulate.selectors.agent_fix_verify")
            with (
                patch.object(mod, "scenario_results", mocks["scenario_results"]),
                patch.object(mod, "run_locked_version", mocks["run_locked_version"]),
                patch.object(
                    mod,
                    "preview_held_back",
                    mocks["preview_held_back"],
                    create=True,
                ),
                patch.object(
                    mod,
                    "environment_split_history",
                    mocks["environment_split_history"],
                    create=True,
                ),
                patch.object(mod, "held_back_keys", mocks["held_back_keys"]),
                patch.object(mod, "pick_held_back", mocks["pick_held_back"]),
                patch.object(mod, "split_seed", mocks["split_seed"], create=True),
                patch.object(
                    mod, "split_held_back", mocks["split_held_back"], create=True
                ),
                patch.object(
                    mod.settings, "AGENT_FIX_MIN_FAILING_CASES", min_failing_cases
                ),
            ):
                return mod.compute_verify_split(source_run), mocks

    tree = ast.parse(_VERIFY_SELECTOR_PATH.read_text(encoding="utf-8"))
    target = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "compute_verify_split"
        ),
        None,
    )
    assert target is not None, "compute_verify_split not found in agent_fix_verify.py"
    mod_ast = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__", names=[ast.alias(name="annotations")], level=0
            ),
            target,
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(mod_ast)
    ns: dict[str, Any] = {
        "HostedHarnessJob": Any,
        "VerifySplit": _StubVerifySplit,
        "majority_passed": _stub_majority_passed,
        "settings": types.SimpleNamespace(
            AGENT_FIX_MIN_FAILING_CASES=min_failing_cases
        ),
        **mocks,
    }
    exec(compile(mod_ast, str(_VERIFY_SELECTOR_PATH), "exec"), ns)  # noqa: S102
    return ns["compute_verify_split"](source_run), mocks


def test_unlocked_verify_split_reuses_coding_agent_held_back_and_excludes_seen() -> (
    None
):
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", (True, True, False), ["g1"]),
        _StubScenarioResult("k2", (True, True, False), ["g1"]),
        _StubScenarioResult("k3", (True, True, False), ["g1"]),
        _StubScenarioResult("k4", (True, True, False), ["g1"]),
    ]
    chosen = _StubHeldBack(
        suite_version_id=uuid4(),
        scenario_keys=("k2", "k4"),
        seen_keys=("k1", "k3"),
        read_keys=("k1", "k3"),
    )

    split, mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
        pick_held_back_fn=lambda _seed, keys: [keys[0]],
    )

    assert split.held_back_keys == ["k2", "k4"]
    assert not (set(split.held_back_keys) & set(chosen.seen_keys))
    mocks["preview_held_back"].assert_called_once_with(env)
    mocks["pick_held_back"].assert_not_called()


def test_unlocked_verify_split_never_holds_back_case_already_read_by_coding_agent() -> (
    None
):
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", (True, True, False), ["g1"]),
        _StubScenarioResult("k2", (True, True, False), ["g1"]),
        _StubScenarioResult("k3", (True, True, False), ["g1"]),
    ]
    chosen = _StubHeldBack(
        suite_version_id=uuid4(),
        scenario_keys=("k1", "k2"),
        seen_keys=("k3",),
        read_keys=("k1",),
    )

    split, _mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
    )

    assert split.held_back_keys == ["k2"]


def test_unlocked_verify_split_without_suite_held_back_uses_env_history_and_seed() -> (
    None
):
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", (True, True, False), ["g1"]),
        _StubScenarioResult("k2", (True, True, False), ["g1"]),
        _StubScenarioResult("k3", (True, True, False), ["g1"]),
        _StubScenarioResult("k4", (True, True, False), ["g1"]),
    ]
    history = _StubSplitHistory(
        carried=frozenset({"k4"}),
        searched=frozenset({"k1", "k2"}),
    )

    split, mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=None,
        split_history=history,
        held_back_keys_fn=lambda _run, _failing, _locked, *, history=None: sorted(
            history.carried
        ),
        min_failing_cases=4,
    )

    assert split.held_back_keys == ["k4"]
    mocks["environment_split_history"].assert_called_once_with(env_id)
    mocks["held_back_keys"].assert_called_once()
    mocks["split_held_back"].assert_not_called()


def test_unlocked_fallback_pick_held_back_uses_env_seed_and_excludes_searched() -> None:
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", (True, True, False), ["g1"]),
        _StubScenarioResult("k2", (True, True, False), ["g1"]),
        _StubScenarioResult("k3", (True, True, False), ["g1"]),
        _StubScenarioResult("k4", (True, True, False), ["g1"]),
    ]
    history = _StubSplitHistory(searched=frozenset({"k1"}))
    captured: list[tuple[str, list[str]]] = []

    def fake_pick(seed: str, keys: list[str]) -> list[str]:
        captured.append((seed, list(keys)))
        return [keys[-1]]

    split, _mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=None,
        split_history=history,
        pick_held_back_fn=fake_pick,
        min_failing_cases=10,
    )

    assert captured == [(f"env:{env_id}", ["k2", "k3", "k4"])]
    assert split.held_back_keys == ["k4"]


def test_locked_version_verify_split_keeps_locked_test_split_behavior() -> None:
    env_id = uuid4()
    locked_id = uuid4()
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=types.SimpleNamespace(id=env_id)
    )
    ran = [
        _StubScenarioResult("k1", (False, False, False), ["g1"]),
        _StubScenarioResult("k2", (True, True, False), ["g1"]),
    ]
    locked = types.SimpleNamespace(id=locked_id, test_keys=frozenset({"k2"}))

    split, mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        locked_version=locked,
        held_back_keys_fn=lambda _run, _failing, _locked: ["k2"],
    )

    assert split.held_back_keys == ["k2"]
    assert split.locked_version_id == locked_id
    mocks["preview_held_back"].assert_not_called()
