"""Unit tests for disjoint verify scenario splits and FixRequest overlap validation."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import AgentFixRun
from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    FixRequest,
    LaunchScenario,
    Surface,
    VerifyChangeSpec,
)
from simulate.selectors.agent_fix_verify import compute_verify_split
from simulate.services.agent_fix_verify import _score_and_finish

SELECTOR = "simulate.selectors.agent_fix_verify"
SERVICE = "simulate.services.agent_fix_verify"


def _scenario(
    key: str,
    *,
    passed: bool | None = None,
    failing_sub_goals: list[str] | None = None,
    trial_outcomes: Sequence[str | None] | None = None,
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
        passed=(not fails if passed is None and outcomes != [None] else passed),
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


def test_agent_fix_launch_serializer_defers_overlap_to_launch_check() -> None:
    from simulate.serializers.agent_fix import AgentFixLaunchSerializer

    ser = AgentFixLaunchSerializer(
        data={
            "source_run_id": str(uuid.uuid4()),
            "target_scenario_keys": ["s-0", "s-1"],
            "protected_scenario_keys": ["s-1", "s-2"],
            "surfaces": ["prompt"],
            "budget_credits": 100,
        }
    )
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["target_scenario_keys"] == ["s-0", "s-1"]
    assert ser.validated_data["protected_scenario_keys"] == ["s-1", "s-2"]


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


def _run_verify_score(
    *,
    base_rows: list[LaunchScenario],
    cand_rows: list[LaunchScenario],
    req: FixRequest,
    dominant_error: tuple[str, int] | None = None,
) -> SimpleNamespace:
    candidate = SimpleNamespace(
        id=uuid.uuid4(),
        agent_version=SimpleNamespace(version_number=8),
        verdict=None,
        outcome=CandidateOutcome.PENDING.value,
        save=MagicMock(),
    )
    candidates_mgr = MagicMock()
    candidates_mgr.all.return_value = [candidate]
    fix_run = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        environment_id=uuid.uuid4(),
        workspace_id=None,
        state=AgentFixRun.State.RUNNING,
        stage="verify",
        step="verify",
        report=None,
        finished_at=None,
        candidates=candidates_mgr,
        save=MagicMock(),
    )
    source_run = SimpleNamespace(id=uuid.uuid4())
    check_run = SimpleNamespace(id=uuid.uuid4())

    def fake_results(run: object) -> list[LaunchScenario]:
        return base_rows if run is source_run else cand_rows

    locked_qs = MagicMock()
    locked_qs.select_for_update.return_value.get.return_value = fix_run

    with (
        patch(f"{SERVICE}.scenario_results", side_effect=fake_results),
        patch(
            f"{SERVICE}.dominant_unjudged_failure", return_value=dominant_error
        ) as dom_mock,
        patch(f"{SERVICE}.close_fix_run") as close_mock,
        patch(f"{SERVICE}.transaction.atomic", return_value=nullcontext()),
        patch.object(AgentFixRun, "no_workspace_objects", locked_qs),
        patch(f"{SERVICE}.notify_fix_run_completed"),
        patch(f"{SERVICE}.schedule_epoch_update"),
    ):
        done = _score_and_finish(fix_run, source_run, check_run, req)

    return SimpleNamespace(
        done=done,
        fix_run=fix_run,
        candidate=candidate,
        check_run=check_run,
        close_mock=close_mock,
        dom_mock=dom_mock,
    )


@pytest.mark.parametrize(
    "unjudged_mode",
    ["unjudged_row", "missing_row", "undecided_trials"],
)
def test_all_passing_baseline_unjudged_candidate_fails_closed(
    unjudged_mode: str,
) -> None:
    """On an all-passing baseline (held_back=[], protected=[]), even 1 unjudged
    candidate scenario out of 4 (75% judged) must fail closed as fix_verify_unjudged."""
    source_run = SimpleNamespace(id=uuid.uuid4())
    base_rows = [_scenario(f"s-{i}") for i in range(4)]

    with (
        patch(f"{SELECTOR}.scenario_results", return_value=base_rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=None),
    ):
        split = compute_verify_split(source_run)

    assert split.target_keys == ["s-0", "s-1", "s-2", "s-3"]
    assert split.held_back_keys == []
    assert split.protected_keys == []

    req = FixRequest(
        target_scenario_keys=split.target_keys,
        protected_scenario_keys=split.protected_keys,
        held_back_scenario_keys=split.held_back_keys,
        failing_sub_goals=split.failing_sub_goals,
        surfaces=[Surface.PROMPT],
        budget_usd=15.0,
        max_minutes=60,
        verify_change=VerifyChangeSpec(
            candidate_agent_version_id=uuid.uuid4(),
            candidate_version_number=8,
            summary="Regression check candidate",
            number=1,
        ),
    ).validate_disjoint_scenario_keys()

    cand_rows = [_scenario(f"s-{i}") for i in range(3)]
    if unjudged_mode == "unjudged_row":
        cand_rows.append(_scenario("s-3", passed=None, trial_outcomes=[None]))
    elif unjudged_mode == "undecided_trials":
        cand_rows.append(
            _scenario("s-3", passed=None, trial_outcomes=["passed", None, "failed"])
        )
    # missing_row omits s-3 from cand_rows entirely

    out = _run_verify_score(
        base_rows=base_rows,
        cand_rows=cand_rows,
        req=req,
        dominant_error=("evidence_unmeasured", 1),
    )

    assert out.done is True
    out.close_mock.assert_called_once()
    assert out.close_mock.call_args.args == (
        out.fix_run.id,
        AgentFixRun.State.FAILED,
    )
    failure = out.close_mock.call_args.kwargs["failure"]
    assert failure["code"] == "fix_verify_unjudged"
    assert "target 3/4 judged" in failure["message"]
    assert "evidence_unmeasured (1)" in failure["message"]
    out.dom_mock.assert_called_once_with(out.check_run, ["s-3"])
    out.candidate.save.assert_not_called()
    out.fix_run.save.assert_not_called()
    assert out.fix_run.state != AgentFixRun.State.READY


def test_all_passing_baseline_all_judged_passing_accepts_and_failure_rejects() -> None:
    """On an all-passing baseline, fully judged passing candidates are accepted
    while a judged failing candidate is rejected as no_improvement."""
    source_run = SimpleNamespace(id=uuid.uuid4())
    base_rows = [_scenario(f"s-{i}") for i in range(4)]

    with (
        patch(f"{SELECTOR}.scenario_results", return_value=base_rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=None),
    ):
        split = compute_verify_split(source_run)

    req = FixRequest(
        target_scenario_keys=split.target_keys,
        protected_scenario_keys=split.protected_keys,
        held_back_scenario_keys=split.held_back_keys,
        failing_sub_goals=split.failing_sub_goals,
        surfaces=[Surface.PROMPT],
        budget_usd=15.0,
        max_minutes=60,
        verify_change=VerifyChangeSpec(
            candidate_agent_version_id=uuid.uuid4(),
            candidate_version_number=8,
            summary="Regression check candidate",
            number=1,
        ),
    ).validate_disjoint_scenario_keys()

    ok = _run_verify_score(
        base_rows=base_rows,
        cand_rows=[_scenario(f"s-{i}") for i in range(4)],
        req=req,
    )
    ok.close_mock.assert_not_called()
    assert ok.fix_run.state == AgentFixRun.State.READY
    assert ok.candidate.outcome == CandidateOutcome.WINNER.value
    assert ok.candidate.verdict["accepted"] is True

    regressed = _run_verify_score(
        base_rows=base_rows,
        cand_rows=[
            *[_scenario(f"s-{i}") for i in range(3)],
            _scenario("s-3", failing_sub_goals=["policy_followed"]),
        ],
        req=req,
    )
    regressed.close_mock.assert_not_called()
    assert regressed.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert regressed.candidate.outcome == CandidateOutcome.REJECTED.value
    assert regressed.candidate.verdict["accepted"] is False


def _no_subgoal_baseline(total: int, mode: str) -> list[LaunchScenario]:
    if mode == "eval_failed":
        first = _scenario(
            "s-0",
            passed=False,
            failing_sub_goals=[],
            trial_outcomes=["failed"],
        )
    elif mode == "errored":
        first = _scenario(
            "s-0",
            passed=None,
            failing_sub_goals=[],
            trial_outcomes=[None],
        )
    else:
        raise ValueError(f"unexpected baseline mode: {mode}")
    return [first, *[_scenario(f"s-{i}") for i in range(1, total)]]


def _verify_request_from_baseline(base_rows: list[LaunchScenario]) -> FixRequest:
    source_run = SimpleNamespace(id=uuid.uuid4())
    with (
        patch(f"{SELECTOR}.scenario_results", return_value=base_rows),
        patch(f"{SELECTOR}.run_locked_version", return_value=None),
    ):
        split = compute_verify_split(source_run)

    assert split.target_keys == [row.key for row in base_rows]
    assert split.held_back_keys == []
    assert split.protected_keys == []
    return FixRequest(
        target_scenario_keys=split.target_keys,
        protected_scenario_keys=split.protected_keys,
        held_back_scenario_keys=split.held_back_keys,
        failing_sub_goals=split.failing_sub_goals,
        surfaces=[Surface.PROMPT],
        budget_usd=15.0,
        max_minutes=60,
        verify_change=VerifyChangeSpec(
            candidate_agent_version_id=uuid.uuid4(),
            candidate_version_number=8,
            summary="Verify candidate",
            number=1,
        ),
    ).validate_disjoint_scenario_keys()


@pytest.mark.parametrize(
    ("total", "baseline_mode", "unjudged_keys", "unjudged_mode"),
    [
        pytest.param(
            4, "eval_failed", ("s-2",), "unjudged_row", id="eval-failed-4-unjudged"
        ),
        pytest.param(
            4, "eval_failed", ("s-2",), "missing_row", id="eval-failed-4-missing"
        ),
        pytest.param(
            5, "eval_failed", ("s-1",), "unjudged_row", id="eval-failed-5-s1-unjudged"
        ),
        pytest.param(
            5, "eval_failed", ("s-4",), "unjudged_row", id="eval-failed-5-s4-unjudged"
        ),
        pytest.param(
            5, "errored", ("s-2",), "unjudged_row", id="errored-5-s2-unjudged"
        ),
        pytest.param(5, "errored", ("s-2",), "missing_row", id="errored-5-s2-missing"),
        pytest.param(
            5, "errored", ("s-2",), "undecided_trials", id="errored-5-s2-undecided"
        ),
        pytest.param(
            8,
            "eval_failed",
            ("s-3", "s-6"),
            "unjudged_row",
            id="eval-failed-8-two-unjudged",
        ),
        pytest.param(
            5, "errored", ("s-0",), "unjudged_row", id="errored-5-to-fix-unjudged"
        ),
    ],
)
def test_no_subgoal_failure_baseline_unjudged_candidate_fails_closed(
    total: int,
    baseline_mode: str,
    unjudged_keys: tuple[str, ...],
    unjudged_mode: str,
) -> None:
    """When a baseline has no failing sub-goals but includes an eval-only-failed
    or errored scenario alongside baseline-passing scenarios, the selector zeroes
    held-back and must-pass; any unjudged or missing candidate target must still
    fail closed as fix_verify_unjudged rather than slipping through at >=75%."""
    base_rows = _no_subgoal_baseline(total, baseline_mode)
    req = _verify_request_from_baseline(base_rows)

    unjudged_set = set(unjudged_keys)
    cand_rows: list[LaunchScenario] = []
    for i in range(total):
        key = f"s-{i}"
        if key not in unjudged_set:
            cand_rows.append(_scenario(key))
        elif unjudged_mode == "unjudged_row":
            cand_rows.append(_scenario(key, passed=None, trial_outcomes=[None]))
        elif unjudged_mode == "undecided_trials":
            cand_rows.append(
                _scenario(key, passed=None, trial_outcomes=["passed", None, "failed"])
            )
        # missing_row omits the key from cand_rows entirely

    out = _run_verify_score(
        base_rows=base_rows,
        cand_rows=cand_rows,
        req=req,
        dominant_error=("evidence_unmeasured", len(unjudged_keys)),
    )

    judged = total - len(unjudged_keys)
    assert out.done is True
    out.close_mock.assert_called_once()
    assert out.close_mock.call_args.args == (
        out.fix_run.id,
        AgentFixRun.State.FAILED,
    )
    failure = out.close_mock.call_args.kwargs["failure"]
    assert failure["code"] == "fix_verify_unjudged"
    assert f"target {judged}/{total} judged" in failure["message"]
    assert "need at least 100%" in failure["message"]
    assert f"evidence_unmeasured ({len(unjudged_keys)})" in failure["message"]
    out.dom_mock.assert_called_once_with(out.check_run, list(unjudged_keys))
    out.candidate.save.assert_not_called()
    out.fix_run.save.assert_not_called()
    assert out.fix_run.state != AgentFixRun.State.READY


@pytest.mark.parametrize("baseline_mode", ["eval_failed", "errored"])
def test_no_subgoal_failure_baseline_all_judged_scores_fix_and_regression(
    baseline_mode: str,
) -> None:
    """When every target is judged on an eval-only-failed or errored baseline,
    fixing s-0 while holding s-1..s-4 accepts, while regressing a baseline-passing
    target or failing to fix s-0 rejects as no_improvement."""
    base_rows = _no_subgoal_baseline(5, baseline_mode)
    req = _verify_request_from_baseline(base_rows)

    ok = _run_verify_score(
        base_rows=base_rows,
        cand_rows=[_scenario(f"s-{i}") for i in range(5)],
        req=req,
    )
    ok.close_mock.assert_not_called()
    assert ok.fix_run.state == AgentFixRun.State.READY
    assert ok.candidate.outcome == CandidateOutcome.WINNER.value
    assert ok.candidate.verdict["accepted"] is True

    regressed = _run_verify_score(
        base_rows=base_rows,
        cand_rows=[
            _scenario("s-0"),
            _scenario("s-1"),
            _scenario("s-2", passed=False, trial_outcomes=["failed"]),
            _scenario("s-3"),
            _scenario("s-4"),
        ],
        req=req,
    )
    regressed.close_mock.assert_not_called()
    assert regressed.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert regressed.candidate.outcome == CandidateOutcome.REJECTED.value
    assert regressed.candidate.verdict["accepted"] is False

    unfixed = _run_verify_score(
        base_rows=base_rows,
        cand_rows=[
            _scenario("s-0", passed=False, trial_outcomes=["failed"]),
            *[_scenario(f"s-{i}") for i in range(1, 5)],
        ],
        req=req,
    )
    unfixed.close_mock.assert_not_called()
    assert unfixed.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert unfixed.candidate.outcome == CandidateOutcome.REJECTED.value
    assert unfixed.candidate.verdict["accepted"] is False
