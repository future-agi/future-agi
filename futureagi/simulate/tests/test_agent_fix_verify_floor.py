"""Unit tests for the verification valid-trial floor (MIN_VALID_SHARE) and compose env forwarding."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from simulate.models import AgentFixRun
from simulate.pydantic_schemas.agent_fix import (
    CandidateOutcome,
    FixRequest,
    LaunchScenario,
    RecheckSpec,
    Surface,
    VerifyChangeSpec,
)
from simulate.selectors.agent_fix_verify import dominant_unjudged_failure
from simulate.services.agent_fix_verify import (
    MIN_VALID_SHARE,
    _below_valid_floor,
    _score_and_finish,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVICE = "simulate.services.agent_fix_verify"
SELECTOR = "simulate.selectors.agent_fix_verify"


def _scenario(
    key: str,
    passed: bool | None,
    *,
    failing_sub_goals: list[str] | None = None,
) -> LaunchScenario:
    return LaunchScenario(
        key=key,
        name=key,
        passed=passed,
        failing_sub_goals=list(failing_sub_goals or []),
        # One trial, as the scenario's result.
        trial_outcomes=[{True: "passed", False: "failed", None: None}[passed]],
    )


def _request(
    *,
    target_keys: list[str],
    held_back_keys: list[str] | None = None,
    protected_keys: list[str] | None = None,
    recheck: bool = False,
) -> FixRequest:
    held = list(held_back_keys or [])
    all_targets = list(dict.fromkeys([*target_keys, *held]))
    return FixRequest(
        recheck=(
            RecheckSpec(
                source_fix_run_id=uuid.uuid4(),
                source_candidate_id=uuid.uuid4(),
                target_agent_version_id=uuid.uuid4(),
                target_version_number=9,
            )
            if recheck
            else None
        ),
        target_scenario_keys=all_targets,
        held_back_scenario_keys=held,
        protected_scenario_keys=list(protected_keys or []),
        failing_sub_goals=["policy_followed"],
        surfaces=[Surface.PROMPT],
        budget_usd=15.0,
        max_minutes=60,
        verify_change=VerifyChangeSpec(
            candidate_agent_version_id=uuid.uuid4(),
            candidate_version_number=8,
            summary="Verify candidate",
            number=1,
        ),
    )


def _fake_fix_run_and_candidate():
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
    return fix_run, candidate


def _run_score(
    *,
    base_rows: list[LaunchScenario],
    cand_rows: list[LaunchScenario],
    req: FixRequest,
    dominant_error: tuple[str, int] | None = None,
):
    fix_run, candidate = _fake_fix_run_and_candidate()
    source_run = SimpleNamespace(id=uuid.uuid4())
    check_run = SimpleNamespace(id=uuid.uuid4())

    def fake_results(run):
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
        patch(f"{SERVICE}.notify_fix_run_completed") as notify_mock,
        patch("simulate.selectors.live_epoch.invalidate_live_snapshots_for_fix_run"),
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
        notify_mock=notify_mock,
    )


@pytest.mark.parametrize(
    ("judged", "total", "expected_below"),
    [
        (0, 0, True),
        (0, 1, True),
        (1, 1, False),
        (2, 3, True),
        (3, 3, False),
        (2, 4, True),
        (3, 4, False),
        (4, 6, True),
        (5, 6, False),
        (8, 12, True),
        (9, 12, False),
    ],
)
def test_below_valid_floor_boundaries(
    judged: int, total: int, expected_below: bool
) -> None:
    assert MIN_VALID_SHARE == 0.75
    assert _below_valid_floor(judged, total) is expected_below


def test_83pct_evidence_unmeasured_closes_as_failed_not_no_improvement() -> None:
    """Dec 9 HR #45 shape: 3/12 target failed, 9/12 target unjudged, 0/6 held-back judged."""
    target_keys = [f"t-{i}" for i in range(12)]
    held_keys = [f"h-{i}" for i in range(6)]
    req = _request(target_keys=target_keys, held_back_keys=held_keys)

    base_rows = [_scenario(k, False) for k in [*target_keys, *held_keys]]
    cand_rows = [
        *[_scenario(k, False) for k in target_keys[:3]],
        *[_scenario(k, None) for k in target_keys[3:]],
        *[_scenario(k, None) for k in held_keys],
    ]

    out = _run_score(
        base_rows=base_rows,
        cand_rows=cand_rows,
        req=req,
        dominant_error=("evidence_unmeasured", 15),
    )

    assert out.done is True
    out.close_mock.assert_called_once()
    call_args = out.close_mock.call_args
    assert call_args.args == (out.fix_run.id, AgentFixRun.State.FAILED)
    failure = call_args.kwargs["failure"]
    assert failure["code"] == "fix_verify_unjudged"
    assert "target 3/12 judged" in failure["message"]
    assert "held-back 0/6 judged" in failure["message"]
    assert "75%" in failure["message"]
    assert "evidence_unmeasured (15)" in failure["message"]
    out.dom_mock.assert_called_once_with(out.check_run, [*target_keys[3:], *held_keys])
    out.candidate.save.assert_not_called()
    out.fix_run.save.assert_not_called()
    assert out.fix_run.state != AgentFixRun.State.NO_IMPROVEMENT


def test_target_meets_floor_but_held_back_below_floor_closes_as_failed() -> None:
    """Target 12/12 judged (>= 75%) but held-back 1/6 judged (< 75%) closes as FAILED."""
    target_keys = [f"t-{i}" for i in range(12)]
    held_keys = [f"h-{i}" for i in range(6)]
    req = _request(target_keys=target_keys, held_back_keys=held_keys)

    base_rows = [_scenario(k, False) for k in [*target_keys, *held_keys]]
    cand_rows = [
        *[_scenario(k, True) for k in target_keys],
        _scenario(held_keys[0], True),
        *[_scenario(k, None) for k in held_keys[1:]],
    ]

    out = _run_score(
        base_rows=base_rows,
        cand_rows=cand_rows,
        req=req,
        dominant_error=("evidence_unmeasured", 5),
    )

    assert out.done is True
    out.close_mock.assert_called_once()
    assert out.close_mock.call_args.args == (
        out.fix_run.id,
        AgentFixRun.State.FAILED,
    )
    failure = out.close_mock.call_args.kwargs["failure"]
    assert failure["code"] == "fix_verify_unjudged"
    assert "held-back 1/6 judged" in failure["message"]
    assert "target " not in failure["message"]
    assert "evidence_unmeasured (5)" in failure["message"]
    out.dom_mock.assert_called_once_with(out.check_run, held_keys[1:])
    out.candidate.save.assert_not_called()
    out.fix_run.save.assert_not_called()


def test_target_below_floor_even_when_held_back_all_judged_closes_as_failed() -> None:
    """Target 8/12 judged (< 75%) closes as FAILED even when held-back is 6/6 judged."""
    target_keys = [f"t-{i}" for i in range(12)]
    held_keys = [f"h-{i}" for i in range(6)]
    req = _request(target_keys=target_keys, held_back_keys=held_keys)

    base_rows = [_scenario(k, False) for k in [*target_keys, *held_keys]]
    cand_rows = [
        *[_scenario(k, True) for k in target_keys[:8]],
        *[_scenario(k, None) for k in target_keys[8:]],
        *[_scenario(k, True) for k in held_keys],
    ]

    out = _run_score(
        base_rows=base_rows,
        cand_rows=cand_rows,
        req=req,
        dominant_error=None,
    )

    assert out.done is True
    out.close_mock.assert_called_once()
    failure = out.close_mock.call_args.kwargs["failure"]
    assert failure["code"] == "fix_verify_unjudged"
    assert "target 8/12 judged" in failure["message"]
    assert "held-back" not in failure["message"]
    assert "dominant error" not in failure["message"]
    out.dom_mock.assert_called_once_with(out.check_run, target_keys[8:])


def test_genuine_zero_percent_pass_rate_closes_cleanly_as_no_improvement() -> None:
    """Regression guard: 0/12 target (passed=False) + 0/6 held-back (passed=False) -> NO_IMPROVEMENT."""
    target_keys = [f"t-{i}" for i in range(12)]
    held_keys = [f"h-{i}" for i in range(6)]
    req = _request(target_keys=target_keys, held_back_keys=held_keys)

    base_rows = [_scenario(k, False) for k in [*target_keys, *held_keys]]
    cand_rows = [_scenario(k, False) for k in [*target_keys, *held_keys]]

    out = _run_score(base_rows=base_rows, cand_rows=cand_rows, req=req)

    assert out.done is True
    out.close_mock.assert_not_called()
    out.dom_mock.assert_not_called()
    assert out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert out.fix_run.report["ending"] == "no_improvement"
    assert out.candidate.outcome == CandidateOutcome.REJECTED.value
    assert out.candidate.verdict["accepted"] is False
    assert out.candidate.verdict["target_pass_rate"] == [0.0, 0.0]
    assert out.candidate.verdict["held_back_pass_rate"] == [0.0, 0.0]
    out.candidate.save.assert_called_once()
    out.fix_run.save.assert_called_once()
    out.notify_mock.assert_called_once_with(out.fix_run.id)


def test_exact_75_percent_floor_scores_normally_and_accepts_winner() -> None:
    """Exactly 75% judged on target (9/12) and held-back (3/4) passes the floor."""
    target_keys = [f"t-{i}" for i in range(12)]
    held_keys = [f"h-{i}" for i in range(4)]
    req = _request(target_keys=target_keys, held_back_keys=held_keys)

    base_rows = [_scenario(k, False) for k in [*target_keys, *held_keys]]
    cand_rows = [
        *[_scenario(k, True) for k in target_keys[:9]],
        *[_scenario(k, None) for k in target_keys[9:]],
        *[_scenario(k, True) for k in held_keys[:3]],
        _scenario(held_keys[3], None),
    ]

    out = _run_score(base_rows=base_rows, cand_rows=cand_rows, req=req)

    assert out.done is True
    out.close_mock.assert_not_called()
    out.dom_mock.assert_not_called()
    assert out.fix_run.state == AgentFixRun.State.READY
    assert out.candidate.outcome == CandidateOutcome.WINNER.value
    assert out.candidate.verdict["accepted"] is True
    assert out.candidate.verdict["target_pass_rate"] == [0.0, 1.0]
    assert out.candidate.verdict["held_back_pass_rate"] == [0.0, 1.0]


def test_empty_held_back_checks_target_floor_only() -> None:
    """When held_keys is empty, only target_eval_keys is checked against the floor."""
    target_keys = [f"t-{i}" for i in range(4)]
    req = _request(target_keys=target_keys, held_back_keys=[])
    base_rows = [_scenario(k, False) for k in target_keys]

    ok = _run_score(
        base_rows=base_rows,
        cand_rows=[
            *[_scenario(k, True) for k in target_keys[:3]],
            _scenario(target_keys[3], None),
        ],
        req=req,
    )
    ok.close_mock.assert_not_called()
    assert ok.fix_run.state == AgentFixRun.State.READY

    short = _run_score(
        base_rows=base_rows,
        cand_rows=[
            *[_scenario(k, True) for k in target_keys[:2]],
            *[_scenario(k, None) for k in target_keys[2:]],
        ],
        req=req,
    )
    short.close_mock.assert_called_once()
    assert short.close_mock.call_args.args == (
        short.fix_run.id,
        AgentFixRun.State.FAILED,
    )
    assert (
        "target 2/4 judged" in short.close_mock.call_args.kwargs["failure"]["message"]
    )


def test_unjudged_protected_scenario_still_records_must_pass_regression() -> None:
    """When target is fully judged and no held-back exists, an unjudged protected case stays a regression."""
    req = _request(
        target_keys=["t-0"],
        held_back_keys=[],
        protected_keys=["p-0"],
    )
    base_rows = [_scenario("t-0", False), _scenario("p-0", True)]
    cand_rows = [_scenario("t-0", True), _scenario("p-0", None)]

    out = _run_score(base_rows=base_rows, cand_rows=cand_rows, req=req)

    out.close_mock.assert_not_called()
    assert out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert out.candidate.verdict["must_pass_regressions"] == ["p-0: unjudged"]


def test_dominant_unjudged_failure_counts_non_agent_codes_and_breaks_ties() -> None:
    fake_run = SimpleNamespace(id=uuid.uuid4())
    metadatas = [
        {
            "hosted_harness_receipt": {
                "failure": {"code": "evidence_unmeasured", "domain": "simulator"}
            }
        },
        {
            "hosted_harness_receipt": {
                "failure": {"code": "evidence_unmeasured", "domain": "world"}
            }
        },
        {
            "hosted_harness_receipt": {
                "failure": {"code": "agent_crashed", "domain": "agent"}
            }
        },
        {
            "hosted_harness_receipt": {
                "failure": {"code": "agent_crashed", "domain": "agent"}
            }
        },
        {
            "hosted_harness_receipt": {
                "failure": {"code": "agent_crashed", "domain": "agent"}
            }
        },
        {
            "hosted_harness_receipt": {
                "failure": {"code": "sandbox_timeout", "domain": "infrastructure"}
            }
        },
        {"hosted_harness_receipt": {}},
        None,
    ]
    mgr = MagicMock()
    mgr.filter.return_value.values_list.return_value = metadatas

    with patch(f"{SELECTOR}.HostedHarnessExecution.no_workspace_objects", mgr):
        assert dominant_unjudged_failure(fake_run, ["a", "a", "b"]) == (
            "evidence_unmeasured",
            2,
        )
        mgr.filter.assert_called_once_with(
            job=fake_run,
            source_scenario__scenario_key__in=["a", "b"],
        )

    # Tie-break is deterministic (alphabetical).
    tie_metadatas = [
        {
            "hosted_harness_receipt": {
                "failure": {"code": "z_err", "domain": "simulator"}
            }
        },
        {
            "hosted_harness_receipt": {
                "failure": {"code": "a_err", "domain": "simulator"}
            }
        },
    ]
    mgr.filter.return_value.values_list.return_value = tie_metadatas
    with patch(f"{SELECTOR}.HostedHarnessExecution.no_workspace_objects", mgr):
        assert dominant_unjudged_failure(fake_run, ["a"]) == ("a_err", 1)

    # Empty keys short-circuits without hitting the DB.
    mgr.filter.reset_mock()
    with patch(f"{SELECTOR}.HostedHarnessExecution.no_workspace_objects", mgr):
        assert dominant_unjudged_failure(fake_run, []) is None
        mgr.filter.assert_not_called()


def _trials(key: str, outcomes: str) -> LaunchScenario:
    """A scenario read over its trials: ``outcomes`` holds one p (passed) or f (failed)
    per trial."""
    trial_outcomes = [{"p": "passed", "f": "failed"}[one] for one in outcomes]
    return LaunchScenario(
        key=key,
        name=key,
        passed="f" not in outcomes,
        failing_sub_goals=["policy_followed"] if "f" in outcomes else [],
        trial_outcomes=trial_outcomes,
    )


def test_a_target_the_baseline_passed_in_most_trials_is_not_a_fix() -> None:
    """Ticket regression: baseline A fails one trial of three; a candidate that passes
    all three only matches the baseline, so it is not a winner."""
    req = _request(target_keys=["a"])

    out = _run_score(
        base_rows=[_trials("a", "pfp")], cand_rows=[_trials("a", "ppp")], req=req
    )

    assert out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert out.candidate.outcome == CandidateOutcome.REJECTED.value
    assert out.candidate.verdict["accepted"] is False
    assert "already passed in most baseline trials" in out.candidate.verdict["reason"]


def test_one_lucky_candidate_trial_is_not_a_fix() -> None:
    req = _request(target_keys=["a"])

    out = _run_score(
        base_rows=[_trials("a", "ffp")], cand_rows=[_trials("a", "pff")], req=req
    )

    assert out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert out.candidate.verdict["target_pass_rate"] == [0.0, 0.0]


def test_a_fix_that_breaks_a_target_the_baseline_passed_in_most_trials_is_rejected() -> (
    None
):
    req = _request(target_keys=["a", "b"])

    out = _run_score(
        base_rows=[_trials("a", "fff"), _trials("b", "pfp")],
        cand_rows=[_trials("a", "ppp"), _trials("b", "ffp")],
        req=req,
    )

    assert out.fix_run.state == AgentFixRun.State.NO_IMPROVEMENT
    assert out.candidate.verdict["accepted"] is False


def test_a_fix_in_most_trials_that_keeps_the_other_targets_wins() -> None:
    req = _request(target_keys=["a", "b"])

    out = _run_score(
        base_rows=[_trials("a", "fff"), _trials("b", "pfp")],
        cand_rows=[_trials("a", "pfp"), _trials("b", "ppf")],
        req=req,
    )

    assert out.fix_run.state == AgentFixRun.State.READY
    assert out.candidate.outcome == CandidateOutcome.WINNER.value


def test_a_recheck_whose_baseline_already_passes_holds_the_targets() -> None:
    """A re-check asks whether the earlier winner still holds: targets the newer
    version already passes in most trials only have to stay passing."""
    req = _request(target_keys=["a"], recheck=True)

    out = _run_score(
        base_rows=[_trials("a", "pfp")], cand_rows=[_trials("a", "ppp")], req=req
    )

    assert out.fix_run.state == AgentFixRun.State.READY


def test_compose_files_forward_agent_fix_e2b_template_reference() -> None:
    distributed = yaml.safe_load(
        (REPO_ROOT / "docker-compose.distributed.yml").read_text(encoding="utf-8")
    )
    assert (
        distributed["x-backend-env"]["AGENT_FIX_E2B_TEMPLATE_REFERENCE"]
        == "${AGENT_FIX_E2B_TEMPLATE_REFERENCE:-}"
    )
    assert (
        distributed["services"]["backend"]["environment"][
            "AGENT_FIX_E2B_TEMPLATE_REFERENCE"
        ]
        == "${AGENT_FIX_E2B_TEMPLATE_REFERENCE:-}"
    )

    standalone = yaml.safe_load(
        (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    assert (
        standalone["services"]["app"]["environment"]["AGENT_FIX_E2B_TEMPLATE_REFERENCE"]
        == "${AGENT_FIX_E2B_TEMPLATE_REFERENCE:-}"
    )
