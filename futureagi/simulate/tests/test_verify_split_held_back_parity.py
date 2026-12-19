"""Behavioral unit tests for held-back parity in compute_verify_split."""

from __future__ import annotations

import types
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from simulate.selectors import agent_fix_verify as mod


@dataclass(frozen=True)
class _StubScenarioResult:
    key: str
    trial_outcomes: tuple[str, ...]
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


def _run_compute_verify_split(
    source_run: Any,
    *,
    ran: list[_StubScenarioResult],
    locked_version: Any = None,
    preview_held_back_val: Any = None,
    split_history: _StubSplitHistory | None = None,
    prior_held_back: list[str] | None = None,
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
        "_prior_verify_held_back_keys": MagicMock(return_value=prior_held_back),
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
    }

    with (
        patch.object(mod, "scenario_results", mocks["scenario_results"]),
        patch.object(mod, "run_locked_version", mocks["run_locked_version"]),
        patch.object(mod, "preview_held_back", mocks["preview_held_back"]),
        patch.object(
            mod, "environment_split_history", mocks["environment_split_history"]
        ),
        patch.object(
            mod,
            "_prior_verify_held_back_keys",
            mocks["_prior_verify_held_back_keys"],
        ),
        patch.object(mod, "held_back_keys", mocks["held_back_keys"]),
        patch.object(mod, "pick_held_back", mocks["pick_held_back"]),
        patch.object(mod, "split_seed", mocks["split_seed"]),
        patch.object(mod.settings, "AGENT_FIX_MIN_FAILING_CASES", min_failing_cases),
    ):
        return mod.compute_verify_split(source_run), mocks


def test_unlocked_verify_split_reuses_coding_agent_held_back_and_excludes_seen() -> (
    None
):
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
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
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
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


def test_unlocked_verify_split_excludes_epoch_searched_keys_and_falls_back_when_empty() -> (
    None
):
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k5", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k6", ("passed", "passed", "failed"), ["g1"]),
    ]
    chosen = _StubHeldBack(
        suite_version_id=uuid4(),
        scenario_keys=("k1",),
        seen_keys=("k2",),
        read_keys=("k3",),
    )
    history = _StubSplitHistory(searched=frozenset({"k1"}))
    captured: list[tuple[str, list[str]]] = []

    def fake_pick(seed: str, keys: list[str]) -> list[str]:
        captured.append((seed, list(keys)))
        return [keys[-1]]

    split, mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
        split_history=history,
        pick_held_back_fn=fake_pick,
        min_failing_cases=10,
    )

    assert captured == [(f"env:{env_id}", ["k4", "k5", "k6"])]
    assert split.held_back_keys == ["k6"]
    assert not (
        set(split.held_back_keys)
        & (set(chosen.seen_keys) | set(chosen.read_keys) | set(history.searched))
    )
    mocks["environment_split_history"].assert_called_once_with(env_id)


def test_unlocked_verify_split_fallback_arms_exclude_seen_and_read_keys() -> None:
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k5", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k6", ("passed", "passed", "failed"), ["g1"]),
    ]
    chosen = _StubHeldBack(
        suite_version_id=uuid4(),
        scenario_keys=("k1",),
        seen_keys=("k2",),
        read_keys=("k3",),
    )
    history = _StubSplitHistory(
        carried=frozenset({"k2", "k5"}),
        searched=frozenset({"k1"}),
    )
    seen_args: list[tuple[list[str], frozenset[str], frozenset[str]]] = []

    def fake_held_back(
        _run: Any,
        failing: dict[str, list[str]],
        _locked: Any,
        *,
        history: Any = None,
    ) -> list[str]:
        seen_args.append(
            (
                sorted(failing.keys()),
                frozenset(history.carried),
                frozenset(history.searched),
            )
        )
        return ["k2", "k3", "k5"]

    split, _mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
        split_history=history,
        held_back_keys_fn=fake_held_back,
        min_failing_cases=4,
    )

    assert seen_args == [
        (
            ["k1", "k4", "k5", "k6"],
            frozenset({"k5"}),
            frozenset({"k1", "k2", "k3"}),
        )
    ]
    assert split.held_back_keys == ["k5"]


def test_unlocked_verify_split_reuses_prior_verify_held_back_across_attempts() -> None:
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
    ]
    chosen = _StubHeldBack(
        suite_version_id=uuid4(),
        scenario_keys=("k2", "k4"),
        seen_keys=("k1",),
        read_keys=("k3",),
    )

    first_split, _first_mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
        split_history=_StubSplitHistory(),
        prior_held_back=None,
    )
    assert first_split.held_back_keys == ["k2", "k4"]

    # After an Epoch searches "k2", a second verify attempt on the same source_run
    # reuses the first verify attempt's held-back keys verbatim.
    second_split, second_mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
        split_history=_StubSplitHistory(searched=frozenset({"k2"})),
        prior_held_back=first_split.held_back_keys,
    )

    assert second_split.held_back_keys == ["k2", "k4"]
    second_mocks["preview_held_back"].assert_not_called()
    second_mocks["environment_split_history"].assert_not_called()


def test_unlocked_verify_split_applies_majority_filter_before_empty_fallback() -> None:
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", ("failed", "failed", "passed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
    ]
    chosen = _StubHeldBack(
        suite_version_id=uuid4(),
        scenario_keys=("k1",),
        seen_keys=(),
        read_keys=(),
    )
    captured: list[tuple[str, list[str]]] = []

    def fake_pick(seed: str, keys: list[str]) -> list[str]:
        captured.append((seed, list(keys)))
        return [keys[0]]

    split, _mocks = _run_compute_verify_split(
        source_run,
        ran=ran,
        preview_held_back_val=chosen,
        pick_held_back_fn=fake_pick,
        min_failing_cases=10,
    )

    # k1 failed in most trials, so primary intersection becomes empty and falls back
    # to pick_held_back over the majority-passing unseen cases [k2, k3, k4].
    assert captured == [(f"env:{env_id}", ["k2", "k3", "k4"])]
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
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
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


def test_unlocked_fallback_pick_held_back_uses_env_seed_and_excludes_searched() -> None:
    env_id = uuid4()
    env = types.SimpleNamespace(id=env_id)
    source_run = types.SimpleNamespace(
        id=uuid4(), environment_id=env_id, environment=env
    )
    ran = [
        _StubScenarioResult("k1", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k3", ("passed", "passed", "failed"), ["g1"]),
        _StubScenarioResult("k4", ("passed", "passed", "failed"), ["g1"]),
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
        _StubScenarioResult("k1", ("failed", "failed", "failed"), ["g1"]),
        _StubScenarioResult("k2", ("passed", "passed", "failed"), ["g1"]),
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
    mocks["_prior_verify_held_back_keys"].assert_not_called()
