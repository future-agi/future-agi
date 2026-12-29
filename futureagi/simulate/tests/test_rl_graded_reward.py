from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

from simulate.services import rl_runs


def test_receipt_reward_marks_all_not_applicable_pass_as_unmeasured_no_score():
    receipt = SimpleNamespace(
        status="passed",
        body={
            "status": "passed",
            "call": {"policy_calls": 2},
            "sub_goals": [
                {"name": "g1", "held": True, "verdict": "not_applicable"},
            ],
            "evaluations": [],
        },
    )
    value, code = rl_runs.receipt_reward(receipt)
    assert value is None
    assert code == "no_score"


def test_receipt_reward_marks_proof_withheld_pass_as_inconclusive():
    receipt = SimpleNamespace(
        status="passed",
        body={
            "status": "passed",
            "call": {"policy_calls": 2},
            "sub_goals": [{"name": "g1", "held": True, "verdict": "pass"}],
            "evaluations": [],
        },
    )
    metadata = {
        "hosted_harness_receipt": receipt.body,
        "harness_verdict_withheld": True,
    }
    value, code = rl_runs.receipt_reward(receipt, call_metadata=metadata)
    assert value is None
    assert code == "inconclusive"


def test_receipt_reward_scores_agent_domain_errored_trial_as_zero_only_when_policy_called():
    called_receipt = SimpleNamespace(
        status="errored",
        body={
            "status": "errored",
            "call": {"policy_calls": 1},
            "failure": {"domain": "agent", "code": "agent_stalled"},
        },
    )
    value, code = rl_runs.receipt_reward(called_receipt)
    assert value == 0.0
    assert code is None

    uncalled_receipt = SimpleNamespace(
        status="errored",
        body={
            "status": "errored",
            "call": {"policy_calls": 0},
            "failure": {"domain": "agent", "code": "agent_stalled"},
        },
    )
    value2, code2 = rl_runs.receipt_reward(uncalled_receipt)
    assert value2 is None
    assert code2 == rl_runs.POLICY_NOT_CALLED


def test_attempt_status_separates_no_score_and_inconclusive_from_grading_error():
    run = SimpleNamespace(cancel_requested_at=None, state="completed", cancel_reason="")
    no_score_exec = SimpleNamespace(
        receipt=SimpleNamespace(
            status="passed",
            body={
                "status": "passed",
                "call": {"policy_calls": 1},
                "sub_goals": [
                    {"name": "g1", "held": True, "verdict": "not_applicable"}
                ],
                "evaluations": [],
            },
        ),
        call_execution=None,
    )
    assert rl_runs._attempt_status(run, no_score_exec) == ("no_score", None, "no_score")


def test_receipt_reward_keeps_platform_domain_errored_trial_as_null():
    receipt = SimpleNamespace(
        status="errored",
        body={
            "status": "errored",
            "call": {"policy_calls": 1},
            "failure": {"domain": "grading", "code": "judge_unavailable"},
        },
    )
    value, code = rl_runs.receipt_reward(receipt)
    assert value is None
    assert code is None


def test_reward_definition_bumped_to_v3_while_accepting_v2():
    assert rl_runs.REWARD_DEFINITION == "futureagi.reward.v3"
    assert "futureagi.reward.v2" in rl_runs.KNOWN_REWARD_DEFINITIONS
    assert "futureagi.reward.v1" in rl_runs.KNOWN_REWARD_DEFINITIONS
    assert rl_runs.reward("passed", 1, "futureagi.reward.v2") == (1.0, None)


def test_rl_evaluations_treats_no_score_and_inconclusive_as_trainer_side_codes(
    monkeypatch,
):
    from simulate.services import rl_evaluations

    assert "no_score" in rl_evaluations._TRAINER_SIDE_CODES
    assert "inconclusive" in rl_evaluations._TRAINER_SIDE_CODES

    finalized = []
    monkeypatch.setattr(
        rl_evaluations,
        "_finalize",
        lambda ev, state, counts, stop_reason="": finalized.append(
            (ev, state, counts, stop_reason)
        ),
    )
    ev = SimpleNamespace(total=10)
    counts = rl_evaluations.Counts(
        graded=2,
        passed=2,
        failed=0,
        ungraded_by=Counter({"no_score": 5, "inconclusive": 3}),
    )
    rl_evaluations.finalize_finished(ev, counts)

    assert len(finalized) == 1
    assert finalized[0][1] == rl_evaluations.RlEvaluation.State.COMPLETED
    assert finalized[0][3] == ""


def test_episode_stamps_scored_reward_definition_for_v2_receipt(monkeypatch):
    monkeypatch.setattr(rl_runs, "_provenance", lambda run, task: {})
    monkeypatch.setattr(
        rl_runs,
        "_transcript",
        lambda call_execution, **kwargs: None,
    )
    run = SimpleNamespace(state="completed")
    execution = SimpleNamespace(
        call_execution_id="exec-1",
        trial_index=0,
        source_scenario=SimpleNamespace(scenario_key="s1"),
        call_execution=None,
        receipt=SimpleNamespace(
            status="errored",
            body={
                "status": "errored",
                "call": {
                    "policy_calls": 1,
                    "reward_definition": "futureagi.reward.v2",
                },
                "failure": {"domain": "agent", "code": "agent_stalled"},
            },
        ),
    )

    episode = rl_runs._episode(run, execution)

    assert episode["reward"] == 0.0
    assert episode["grading"]["reward_definition"] == rl_runs.REWARD_DEFINITION


def test_evaluation_view_uses_session_reward_version_for_policy_only(monkeypatch):
    from datetime import UTC, datetime

    from simulate.services import rl_evaluations, rl_sessions

    monkeypatch.setattr(
        rl_evaluations,
        "_counts_of",
        lambda ev: rl_evaluations.Counts(
            graded=2, passed=1, failed=1, ungraded_by=Counter()
        ),
    )
    monkeypatch.setattr(rl_evaluations, "_in_flight_of", lambda ev: (0, 0))
    monkeypatch.setattr(rl_evaluations, "exposures_of", lambda ev: 1)

    now = datetime(2026, 1, 1, tzinfo=UTC)
    base_kwargs = {
        "id": "eval-1",
        "env_name": "env",
        "checkpoint_id": "ckpt-1",
        "state": rl_evaluations.RlEvaluation.State.COMPLETED,
        "stop_reason": "",
        "trials": 1,
        "test_tasks": 2,
        "total": 2,
        "release": {},
        "created_at": now,
        "ended_at": now,
    }
    policy_view = rl_evaluations.evaluation_view(
        SimpleNamespace(mode=rl_evaluations.POLICY_ONLY, **base_kwargs)
    )
    hosted_view = rl_evaluations.evaluation_view(
        SimpleNamespace(mode=rl_evaluations.HOSTED_AGENT, **base_kwargs)
    )

    assert policy_view["reward_definition"] == rl_sessions.REWARD_VERSION
    assert hosted_view["reward_definition"] == rl_runs.REWARD_DEFINITION
