"""Tests aligning non-hosted-environment error outcomes across scenario rollups."""

from __future__ import annotations

import pytest

from simulate.services.run_reliability_v3 import (
    rollup_trial_outcome,
    run_scenario_totals,
    scenario_rollup,
    scenario_trials,
)
from simulate.services.run_results_v3_page import RUN_VERDICTS_SHAPE, SCENARIOS_SHAPE


@pytest.mark.parametrize(
    ("outcome", "environment_error", "expected"),
    [
        ("error", False, "failed"),
        ("error", True, "error"),
        ("passed", False, "passed"),
        ("failed", False, "failed"),
        ("inconclusive", False, "inconclusive"),
        ("cancelled", False, "cancelled"),
        ("no_score", False, "no_score"),
        (None, False, None),
    ],
)
def test_rollup_trial_outcome_normalises_non_environment_errors(
    outcome, environment_error, expected
):
    result = rollup_trial_outcome(outcome, environment_error=environment_error)
    assert result == expected


def test_run_scenario_totals_counts_non_hosted_errors_as_failed():
    rows = [
        *[
            {
                "result_scenario_ref": f"pass-{idx}",
                "result_outcome": "passed",
                "result_environment_error": False,
            }
            for idx in range(5)
        ],
        *[
            {
                "result_scenario_ref": f"err-{idx}",
                "result_outcome": "error",
                "result_environment_error": False,
            }
            for idx in range(5)
        ],
    ]

    totals = run_scenario_totals(rows, ended=True)

    assert totals["scenarios_total"] == 10
    assert totals["scenarios_passed"] == 5
    assert totals["scenarios_failed"] == 5
    assert totals["scenarios_not_scored"] == 0
    assert totals["scenario_pass_rate"] == 50.0


def test_run_scenario_totals_keeps_hosted_environment_errors_and_other_unscored():
    rows = [
        {
            "result_scenario_ref": "pass-1",
            "result_outcome": "passed",
            "result_environment_error": False,
        },
        {
            "result_scenario_ref": "hosted-env-err",
            "result_outcome": "error",
            "result_environment_error": True,
        },
        {
            "result_scenario_ref": "inconclusive-1",
            "result_outcome": "inconclusive",
            "result_environment_error": False,
        },
        {
            "result_scenario_ref": "cancelled-1",
            "result_outcome": "cancelled",
            "result_environment_error": False,
        },
        {
            "result_scenario_ref": "no-score-1",
            "result_outcome": "no_score",
            "result_environment_error": False,
        },
    ]

    totals = run_scenario_totals(rows, ended=True)

    assert totals["scenarios_passed"] == 1
    assert totals["scenarios_failed"] == 0
    assert totals["scenarios_not_scored"] == 4
    assert totals["scenario_pass_rate"] == 100.0


def test_scenario_rollup_preserves_trial_outcome_while_marking_scenario_failed():
    trials = scenario_trials([("call-1", 1, "error")])

    non_env = scenario_rollup(
        trials,
        ended=True,
        rollup_outcomes=[rollup_trial_outcome("error", environment_error=False)],
    )
    assert non_env["result"] == "failed"
    assert non_env["trials_scored"] == 1
    assert non_env["trials"][0]["outcome"] == "error"

    env_err = scenario_rollup(
        trials,
        ended=True,
        rollup_outcomes=[rollup_trial_outcome("error", environment_error=True)],
    )
    assert env_err["result"] == "not_scored"
    assert env_err["trials_scored"] == 0
    assert env_err["trials"][0]["outcome"] == "error"


def test_cache_shapes_bumped_for_error_rollup_change():
    assert SCENARIOS_SHAPE.startswith("scenarios:v6:")
    assert RUN_VERDICTS_SHAPE.startswith("run-verdicts:v3:")
