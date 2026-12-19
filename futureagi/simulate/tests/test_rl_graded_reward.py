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
