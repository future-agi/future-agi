from __future__ import annotations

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


def test_receipt_reward_scores_agent_domain_errored_trial_as_zero():
    receipt = SimpleNamespace(
        status="errored",
        body={
            "status": "errored",
            "call": {"policy_calls": 0},
            "failure": {"domain": "agent", "code": "agent_stalled"},
        },
    )
    value, code = rl_runs.receipt_reward(receipt)
    assert value == 0.0
    assert code is None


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
