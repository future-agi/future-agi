"""Unit tests for the CI/CD verdict logic. Nothing here touches the database."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from sdk.utils.cicd_verdict import (
    build_baseline_diff,
    build_gate_config,
    build_verdict,
    get_gate,
)

PASS_FAIL = "Tone Check"
SCORE = "Groundedness"


def _gate(*thresholds, baseline_version=None):
    return {"thresholds": list(thresholds), "baseline_version": baseline_version}


def _counts(completed=10, failed=0, usable=None):
    """Status counts; every completed evaluation holds a result unless ``usable``."""
    usable = completed if usable is None else usable
    return {
        "completed": completed,
        "failed": failed,
        "with_pass_fail": usable,
        "with_score": usable,
    }


class TestGateConfig:
    def test_no_thresholds_and_no_baseline_stores_nothing(self):
        assert build_gate_config({"project_name": "p", "version": "v1"}) == {}

    def test_thresholds_and_baseline_are_stored_under_gate(self):
        config = build_gate_config(
            {
                "thresholds": [
                    {
                        "eval_template": PASS_FAIL,
                        "min_pass_rate": 80.0,
                        "metric": "pass_rate",
                    }
                ],
                "baseline_version": "v1",
            }
        )

        assert config == {
            "gate": {
                "thresholds": [
                    {
                        "eval_template": PASS_FAIL,
                        "min_pass_rate": 80.0,
                        "metric": "pass_rate",
                    }
                ],
                "baseline_version": "v1",
            }
        }

    @pytest.mark.parametrize("eval_data", [None, {}, [], {"gate": "x"}])
    def test_runs_without_a_stored_gate_have_none(self, eval_data):
        assert get_gate(SimpleNamespace(eval_data=eval_data)) is None

    def test_stored_gate_is_read_back(self):
        gate = _gate({"eval_template": PASS_FAIL, "min_pass_rate": 50.0})
        assert get_gate(SimpleNamespace(eval_data={"gate": gate})) == gate


class TestThresholds:
    def test_all_thresholds_met_passes(self):
        verdict = build_verdict(
            _gate(
                {
                    "eval_template": PASS_FAIL,
                    "min_pass_rate": 80.0,
                    "metric": "pass_rate",
                },
                {
                    "eval_template": SCORE,
                    "min_average_score": 70.0,
                    "metric": "average_score",
                },
            ),
            {PASS_FAIL: 80.0, SCORE: Decimal("71.5")},
            {PASS_FAIL: _counts(), SCORE: _counts()},
        )

        assert verdict["status"] == "pass"
        assert verdict["passed"] is True
        assert [check["passed"] for check in verdict["checks"]] == [True, True]
        assert verdict["checks"][1]["value"] == 71.5
        assert verdict["checks"][1]["min_value"] == 70.0
        assert verdict["baseline_version"] is None
        assert verdict["baseline_diff"] is None

    def test_threshold_not_met_fails_with_a_reason(self):
        verdict = build_verdict(
            _gate({"eval_template": PASS_FAIL, "min_pass_rate": 90.0}),
            {PASS_FAIL: 80.0},
            {PASS_FAIL: _counts()},
        )

        assert verdict["status"] == "fail"
        assert verdict["passed"] is False
        check = verdict["checks"][0]
        assert check["passed"] is False
        assert check["metric"] == "pass_rate"
        assert check["reasons"] == ["80.0 is below the minimum of 90.0."]

    def test_float_noise_at_the_threshold_still_passes(self):
        verdict = build_verdict(
            _gate({"eval_template": SCORE, "min_average_score": 29.0}),
            {SCORE: 0.29 * 100},
            {SCORE: _counts()},
        )

        assert verdict["status"] == "pass"

    def test_eval_without_completed_results_fails(self):
        verdict = build_verdict(
            _gate({"eval_template": PASS_FAIL, "min_pass_rate": 0.0}),
            {},
            {},
        )

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["reasons"] == ["No completed results."]

    def test_errored_evaluations_fail_the_eval(self):
        verdict = build_verdict(
            _gate({"eval_template": PASS_FAIL, "min_pass_rate": 50.0}),
            {PASS_FAIL: 100.0},
            {PASS_FAIL: _counts(completed=1, failed=9)},
        )

        check = verdict["checks"][0]
        assert verdict["status"] == "fail"
        assert check["completed_count"] == 1
        assert check["failed_count"] == 9
        assert check["reasons"] == ["9 evaluation(s) errored."]

    def test_score_averaged_over_part_of_the_run_fails(self):
        # 9 completed evaluations without a score and 1 at 0.9 average to 90.
        verdict = build_verdict(
            _gate(
                {
                    "eval_template": SCORE,
                    "min_average_score": 50.0,
                    "metric": "average_score",
                }
            ),
            {SCORE: 90.0},
            {SCORE: _counts(completed=10, usable=1)},
        )

        check = verdict["checks"][0]
        assert verdict["status"] == "fail"
        assert verdict["passed"] is False
        assert check["value"] == 90.0
        assert check["completed_count"] == 10
        assert check["usable_count"] == 1
        assert check["reasons"] == [
            "9 of 10 completed evaluation(s) have no finite score."
        ]

    def test_pass_rate_with_results_missing_fails(self):
        verdict = build_verdict(
            _gate({"eval_template": PASS_FAIL, "min_pass_rate": 10.0}),
            {PASS_FAIL: 10.0},
            {PASS_FAIL: _counts(completed=10, usable=1)},
        )

        check = verdict["checks"][0]
        assert verdict["status"] == "fail"
        assert check["metric"] == "pass_rate"
        assert check["reasons"] == [
            "9 of 10 completed evaluation(s) have no Pass/Fail result."
        ]

    def test_missing_usable_count_fails_closed(self):
        verdict = build_verdict(
            _gate({"eval_template": SCORE, "min_average_score": 0.0}),
            {SCORE: 90.0},
            {SCORE: {"completed": 3, "failed": 0}},
        )

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["usable_count"] == 0

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="inf"),
            pytest.param(float("-inf"), id="minus-inf"),
            pytest.param(Decimal("NaN"), id="decimal-nan"),
            pytest.param(Decimal("Infinity"), id="decimal-inf"),
        ],
    )
    def test_non_finite_value_fails(self, value):
        # NaN compares false with everything, so it must never reach the
        # minimum or regression comparisons.
        verdict = build_verdict(
            _gate(
                {
                    "eval_template": SCORE,
                    "min_average_score": 50.0,
                    "max_regression": 5.0,
                },
                baseline_version="v1",
            ),
            {SCORE: value},
            {SCORE: _counts()},
            {SCORE: 70.0},
        )

        check = verdict["checks"][0]
        assert verdict["status"] == "fail"
        assert check["value"] is None
        assert check["delta"] is None
        assert "No finite result value." in check["reasons"]

    def test_non_finite_baseline_value_fails_regression_checks(self):
        verdict = build_verdict(
            _gate(
                {"eval_template": SCORE, "max_regression": 5.0},
                baseline_version="v1",
            ),
            {SCORE: 65.0},
            {SCORE: _counts()},
            {SCORE: float("nan")},
        )

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["baseline_value"] is None
        assert verdict["checks"][0]["reasons"] == [
            "The baseline has no result for this eval."
        ]

    def test_ungated_evals_do_not_affect_the_verdict(self):
        verdict = build_verdict(
            _gate({"eval_template": PASS_FAIL, "min_pass_rate": 50.0}),
            {PASS_FAIL: 60.0, SCORE: 1.0},
            {PASS_FAIL: _counts(), SCORE: _counts(failed=3)},
        )

        assert verdict["status"] == "pass"
        assert [check["eval_template"] for check in verdict["checks"]] == [PASS_FAIL]


class TestBaseline:
    def test_diff_against_the_baseline(self):
        verdict = build_verdict(
            _gate(
                {"eval_template": PASS_FAIL, "min_pass_rate": 50.0},
                baseline_version="v1",
            ),
            {PASS_FAIL: 80.0, SCORE: 65.0},
            {PASS_FAIL: _counts()},
            {PASS_FAIL: 50.0, SCORE: 70.0},
        )

        assert verdict["status"] == "pass"
        assert verdict["baseline_version"] == "v1"
        assert verdict["baseline_found"] is True
        assert verdict["checks"][0]["baseline_value"] == 50.0
        assert verdict["checks"][0]["delta"] == 30.0
        assert verdict["baseline_diff"] == [
            {
                "eval_template": SCORE,
                "value": 65.0,
                "baseline_value": 70.0,
                "delta": -5.0,
            },
            {
                "eval_template": PASS_FAIL,
                "value": 80.0,
                "baseline_value": 50.0,
                "delta": 30.0,
            },
        ]

    def test_regression_beyond_the_allowance_fails(self):
        verdict = build_verdict(
            _gate(
                {"eval_template": SCORE, "max_regression": 2.0},
                baseline_version="v1",
            ),
            {SCORE: 65.0},
            {SCORE: _counts()},
            {SCORE: 70.0},
        )

        assert verdict["status"] == "fail"
        assert verdict["checks"][0]["reasons"] == [
            "Dropped 5.0 points from the baseline; at most 2.0 is allowed."
        ]

    def test_regression_within_the_allowance_passes(self):
        verdict = build_verdict(
            _gate(
                {"eval_template": SCORE, "max_regression": 5.0},
                baseline_version="v1",
            ),
            {SCORE: 65.0},
            {SCORE: _counts()},
            {SCORE: 70.0},
        )

        assert verdict["status"] == "pass"

    def test_missing_baseline_run_fails_regression_checks(self):
        verdict = build_verdict(
            _gate(
                {"eval_template": SCORE, "max_regression": 5.0},
                baseline_version="deleted",
            ),
            {SCORE: 65.0},
            {SCORE: _counts()},
            None,
        )

        assert verdict["status"] == "fail"
        assert verdict["baseline_found"] is False
        assert verdict["baseline_diff"] is None
        assert verdict["checks"][0]["reasons"] == [
            "The baseline has no result for this eval."
        ]

    def test_baseline_without_thresholds_is_neutral(self):
        verdict = build_verdict(
            _gate(baseline_version="v1"),
            {SCORE: 65.0},
            {SCORE: _counts()},
            {SCORE: 70.0},
        )

        assert verdict["status"] == "neutral"
        assert verdict["passed"] is True
        assert verdict["checks"] == []
        assert verdict["baseline_diff"][0]["delta"] == -5.0

    def test_choices_evals_diff_per_choice(self):
        diff = build_baseline_diff(
            {"Sentiment": {"positive": 60.0, "negative": 40.0}},
            {"Sentiment": {"positive": 50.0, "neutral": 10.0}},
        )

        assert diff == [
            {
                "eval_template": "Sentiment",
                "choices": {
                    "negative": {
                        "value": 40.0,
                        "baseline_value": None,
                        "delta": None,
                    },
                    "neutral": {
                        "value": None,
                        "baseline_value": 10.0,
                        "delta": None,
                    },
                    "positive": {
                        "value": 60.0,
                        "baseline_value": 50.0,
                        "delta": 10.0,
                    },
                },
            }
        ]
