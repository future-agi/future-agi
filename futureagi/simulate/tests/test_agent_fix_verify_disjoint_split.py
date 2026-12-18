"""Unit tests for disjoint verify scenario splits and FixRequest overlap validation."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.pydantic_schemas.agent_fix import FixRequest, LaunchScenario, Surface
from simulate.selectors.agent_fix_verify import compute_verify_split

SELECTOR = "simulate.selectors.agent_fix_verify"


def _scenario(
    key: str,
    *,
    failing_sub_goals: list[str] | None = None,
    trial_outcomes: list[str] | None = None,
) -> LaunchScenario:
    fails = list(failing_sub_goals or [])
    outcomes = (
        list(trial_outcomes)
        if trial_outcomes is not None
        else (["failed"] if fails else ["passed"])
    )
    return LaunchScenario(
        key=key,
        name=key,
        passed=not fails,
        failing_sub_goals=fails,
        trial_outcomes=outcomes,
    )


def _fix_request(
    *,
    target_keys: list[str],
    protected_keys: list[str] | None = None,
    held_back_keys: list[str] | None = None,
) -> FixRequest:
    return FixRequest(
        target_scenario_keys=target_keys,
        protected_scenario_keys=list(protected_keys or []),
        held_back_scenario_keys=list(held_back_keys or []),
        failing_sub_goals=["regression_check"],
        surfaces=[Surface.PROMPT],
        budget_usd=15.0,
        max_minutes=60,
    )


def test_all_passing_baseline_unlocked_produces_disjoint_split_and_no_held_back() -> (
    None
):
    source_run = SimpleNamespace(id=uuid.uuid4())
    rows = [_scenario(f"s-{i}") for i in range(4)]

    with (
        patch(f"{SELECTOR}.scenario_results", return_value=rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=None),
    ):
        split = compute_verify_split(source_run)

    assert split.total_count == 4
    assert split.target_keys == ["s-0", "s-1", "s-2", "s-3"]
    assert split.held_back_keys == []
    assert split.protected_keys == []
    assert set(split.target_keys).isdisjoint(split.protected_keys)
    assert set(split.held_back_keys).isdisjoint(split.protected_keys)
    assert split.failing_sub_goals == ["regression_check"]
    assert split.flaky_only is False

    req = _fix_request(
        target_keys=split.target_keys,
        protected_keys=split.protected_keys,
        held_back_keys=split.held_back_keys,
    )
    assert req.target_scenario_keys == split.target_keys
    assert req.protected_scenario_keys == []
    assert req.held_back_scenario_keys == []


def test_all_passing_baseline_locked_version_produces_disjoint_split_and_no_held_back() -> (
    None
):
    source_run = SimpleNamespace(id=uuid.uuid4())
    locked = SimpleNamespace(id=uuid.uuid4(), test_keys=frozenset({"s-1"}))
    rows = [_scenario("s-0"), _scenario("s-1"), _scenario("s-2")]

    with (
        patch(f"{SELECTOR}.scenario_results", return_value=rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=locked),
    ):
        split = compute_verify_split(source_run)

    assert split.target_keys == ["s-0", "s-1", "s-2"]
    assert split.held_back_keys == []
    assert split.protected_keys == []
    assert split.locked_version_id == locked.id
    assert set(split.target_keys).isdisjoint(split.protected_keys)


def test_mixed_baseline_split_preserves_failing_targets_and_passing_protected() -> None:
    source_run = SimpleNamespace(id=uuid.uuid4())
    rows = [
        _scenario("fail-0", failing_sub_goals=["refunded"], trial_outcomes=["failed"]),
        _scenario("pass-0", trial_outcomes=["passed"]),
        _scenario("pass-1", trial_outcomes=["passed"]),
    ]

    with (
        patch(f"{SELECTOR}.scenario_results", return_value=rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=None),
    ):
        split = compute_verify_split(source_run)

    assert split.target_keys == ["fail-0"]
    assert split.held_back_keys == []
    assert split.protected_keys == ["pass-0", "pass-1"]
    assert split.failing_sub_goals == ["refunded"]
    assert split.flaky_only is False
    assert set(split.target_keys).isdisjoint(split.protected_keys)


def test_mixed_baseline_with_locked_version_keeps_majority_passing_held_back() -> None:
    source_run = SimpleNamespace(id=uuid.uuid4())
    locked = SimpleNamespace(id=uuid.uuid4(), test_keys=frozenset({"flaky-test"}))
    rows = [
        _scenario(
            "fail-train",
            failing_sub_goals=["refunded"],
            trial_outcomes=["failed", "failed", "failed"],
        ),
        _scenario(
            "flaky-test",
            failing_sub_goals=["refunded"],
            trial_outcomes=["passed", "failed", "passed"],
        ),
        _scenario("pass-train", trial_outcomes=["passed", "passed", "passed"]),
    ]

    with (
        patch(f"{SELECTOR}.scenario_results", return_value=rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=locked),
        patch(f"{SELECTOR}.held_back_keys", return_value=["flaky-test"]),
    ):
        split = compute_verify_split(source_run)

    assert split.target_keys == ["fail-train", "flaky-test"]
    assert split.held_back_keys == ["flaky-test"]
    assert split.protected_keys == ["pass-train"]
    assert set(split.target_keys).isdisjoint(split.protected_keys)
    assert set(split.held_back_keys).isdisjoint(split.protected_keys)


def test_fix_request_intake_rejects_overlapping_target_and_protected_scenario_keys() -> (
    None
):
    req = _fix_request(
        target_keys=["s-0", "s-1"],
        protected_keys=["s-1", "s-2"],
    )
    with pytest.raises(ValueError, match="must be disjoint"):
        req.validate_disjoint_scenario_keys()


def test_fix_request_allows_disjoint_target_and_protected_scenario_keys() -> None:
    req = _fix_request(
        target_keys=["s-0", "s-1"],
        protected_keys=["s-2", "s-3"],
    ).validate_disjoint_scenario_keys()
    assert req.target_scenario_keys == ["s-0", "s-1"]
    assert req.protected_scenario_keys == ["s-2", "s-3"]


def test_fix_request_model_validate_allows_legacy_overlapping_persisted_payload() -> (
    None
):
    legacy = _fix_request(
        target_keys=["s-0", "s-1"],
        protected_keys=["s-1", "s-2"],
    ).model_dump(mode="json")
    parsed = FixRequest.model_validate(legacy)
    assert parsed.target_scenario_keys == ["s-0", "s-1"]
    assert parsed.protected_scenario_keys == ["s-1", "s-2"]


def test_agent_fix_launch_serializer_rejects_overlapping_scenario_keys() -> None:
    import ast
    from pathlib import Path

    from rest_framework import serializers

    ser_path = Path(__file__).resolve().parents[1] / "serializers" / "agent_fix.py"
    tree = ast.parse(ser_path.read_text(encoding="utf-8"), filename=str(ser_path))
    cls_node = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "AgentFixLaunchSerializer"
    )
    validate_node = next(
        n
        for n in cls_node.body
        if isinstance(n, ast.FunctionDef) and n.name == "validate"
    )

    class _Base:
        def validate(self, attrs):
            return attrs

    ns = {"serializers": serializers, "_Base": _Base}
    cls_stub = ast.ClassDef(
        name="_TestLaunchSerializer",
        bases=[ast.Name(id="_Base", ctx=ast.Load())],
        keywords=[],
        body=[validate_node],
        decorator_list=[],
        type_params=[],
    )
    ast.fix_missing_locations(cls_stub)
    exec(
        compile(ast.Module(body=[cls_stub], type_ignores=[]), str(ser_path), "exec"), ns
    )
    ser = ns["_TestLaunchSerializer"]()

    with pytest.raises(serializers.ValidationError) as exc_info:
        ser.validate(
            {
                "target_scenario_keys": ["s-0", "s-1"],
                "protected_scenario_keys": ["s-1", "s-2"],
            }
        )
    assert "protected_scenario_keys" in exc_info.value.detail

    ok = ser.validate(
        {
            "target_scenario_keys": ["s-0", "s-1"],
            "protected_scenario_keys": ["s-2", "s-3"],
        }
    )
    assert ok["target_scenario_keys"] == ["s-0", "s-1"]
    assert ok["protected_scenario_keys"] == ["s-2", "s-3"]


def test_launch_fix_run_translates_overlapping_keys_to_http_400_hosted_harness_error() -> (
    None
):
    from pathlib import Path

    runs_src = (
        Path(__file__).resolve().parents[1] / "services" / "agent_fix_runs.py"
    ).read_text(encoding="utf-8")
    assert "except ValueError as exc:" in runs_src
    assert '"fix_scenarios_overlap"' in runs_src
    assert "status_code=400" in runs_src
