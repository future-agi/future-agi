"""Regression tests for pass^1 / pass^k and the scenario-clustered interval."""

import itertools
import random
from unittest.mock import MagicMock

import pytest

from simulate.services.run_reliability_v3 import (
    build_reliability,
    scenario_interval,
)


def _reliability(calls, trials, *, ended=False):
    queryset = MagicMock()
    rows = queryset.order_by.return_value.annotate.return_value.values_list
    rows.return_value.iterator.return_value = iter(
        (
            f"call-{index}",
            entry[0],
            entry[1],
            entry[2],
            None,
            True,
            entry[3] if len(entry) > 3 else None,
            entry[4] if len(entry) > 4 else False,
        )
        for index, entry in enumerate(calls)
    )
    return build_reliability(queryset, trials=trials, ended=ended)


def test_interval_is_withheld_below_ten_scenarios():
    assert scenario_interval([(1, 3)] * 9) is None
    assert scenario_interval([(1, 3)] * 9 + [(0, 0)]) is None
    assert scenario_interval([(1, 3)] * 10) is not None


def test_interval_counts_scenarios_not_trials():
    # Same 60 verdicts and pooled rate, split across 20 vs 60 scenarios. Fewer,
    # all-or-nothing scenarios carry less information, so their range is wider.
    clustered = scenario_interval([(3, 3)] * 12 + [(0, 3)] * 8)
    spread = scenario_interval([(1, 1)] * 36 + [(0, 1)] * 24)
    assert clustered["low"] < 60.0 < clustered["high"]
    assert spread["low"] < 60.0 < spread["high"]
    assert clustered["high"] - clustered["low"] > spread["high"] - spread["low"]
    assert clustered["scenarios"] == 20
    assert clustered["evaluated"] == 60


@pytest.mark.parametrize(
    "clusters",
    [[(3, 3)] * 12, [(2, 3)] * 10, [(0, 3)] * 10],
    ids=["all-pass", "all-two-of-three", "all-fail"],
)
def test_interval_keeps_width_when_every_scenario_agrees(clusters):
    interval = scenario_interval(clusters)
    assert interval["high"] - interval["low"] > 10
    # No spread between scenarios: one verdict per scenario, not per trial.
    assert interval["effective_n"] == len(clusters)


def test_one_failed_trial_does_not_raise_the_floor():
    all_pass = scenario_interval([(3, 3)] * 10)
    one_fail = scenario_interval([(3, 3)] * 9 + [(2, 3)])
    assert one_fail["low"] <= all_pass["low"]
    assert one_fail["high"] - one_fail["low"] >= all_pass["high"] - all_pass["low"]
    # Trials of one scenario never count as independent samples.
    assert one_fail["effective_n"] <= one_fail["scenarios"]


def test_failing_any_passed_trial_never_raises_the_floor():
    # Every run of ten scenarios at three trials, each with one passed trial
    # turned into a failed one, scenarios unchanged.
    for passes in itertools.combinations_with_replacement(range(4), 10):
        before = scenario_interval([(passed, 3) for passed in passes])
        for index in sorted({passes.index(passed) for passed in passes if passed}):
            worse = list(passes)
            worse[index] -= 1
            after = scenario_interval([(passed, 3) for passed in worse])
            assert after["low"] <= before["low"], (passes, index)


def test_one_failed_trial_does_not_raise_the_floor_at_ten_trials():
    # Many trials per scenario: a near all-or-nothing run is where a size taken
    # from the spread of rates grew faster than the rate fell.
    before = scenario_interval([(10, 10)] * 9 + [(0, 10)])
    after = scenario_interval([(10, 10)] * 8 + [(9, 10), (0, 10)])
    assert after["low"] <= before["low"]
    assert after["effective_n"] == before["effective_n"] == 10


def test_failing_a_passed_trial_never_raises_the_floor_at_any_trial_count():
    # Up to twenty trials per scenario, uneven across scenarios, mostly all or
    # nothing.
    rng = random.Random(0)
    for _ in range(500):
        clusters = []
        for _ in range(rng.randint(10, 20)):
            n = rng.randint(1, 20)
            clusters.append((rng.choice([n, n, n, n - 1, 0, rng.randint(0, n)]), n))
        before = scenario_interval(clusters)
        for index, (passed, n) in enumerate(clusters):
            if not passed:
                continue
            worse = list(clusters)
            worse[index] = (passed - 1, n)
            after = scenario_interval(worse)
            assert after["low"] <= before["low"], (clusters, index)


@pytest.mark.parametrize("scenarios", [10, 20, 50])
def test_interval_covers_a_near_perfect_agent(scenarios):
    # Near-perfect agents are where people read this number hardest, and where a
    # range built only from the observed scenario rates collapses.
    rng = random.Random(scenarios)
    true_rate, k, runs = 0.99, 3, 400
    covered = 0
    for _ in range(runs):
        clusters = [
            (sum(rng.random() < true_rate for _ in range(k)), k)
            for _ in range(scenarios)
        ]
        interval = scenario_interval(clusters)
        covered += interval["low"] <= true_rate * 100 <= interval["high"]
    assert covered / runs >= 0.9


def test_pass_hat_metrics_leave_inconclusive_trials_out():
    calls = [
        ("all-pass", "All pass", "passed"),
        ("all-pass", "All pass", "passed"),
        ("all-pass", "All pass", "passed"),
        ("two-of-three", "Two of three", "passed"),
        ("two-of-three", "Two of three", "passed"),
        ("two-of-three", "Two of three", "failed"),
        ("pass-error", "Pass plus error", "passed"),
        ("pass-error", "Pass plus error", "passed"),
        ("pass-error", "Pass plus error", "error", None, True),
        ("all-error", "All error", "error", None, True),
        ("all-error", "All error", "inconclusive"),
        ("all-error", "All error", "error", None, True),
    ]

    result = _reliability(calls, trials=3)

    assert result["k"] == 3
    assert result["inconclusive"] == 4
    # (1 + 2/3 + 1) / 3 conclusive scenarios; all-error has no evaluated trial.
    assert result["pass_hat_1"] == 88.89
    # Only scenarios whose 3 trials were all conclusive can show 3 of 3 passing.
    assert result["pass_hat_k_scenarios"] == 2
    assert result["pass_hat_k_passed"] == 1
    assert result["pass_hat_k"] == 50.0
    # pass^k drops pass-error and all-error, so the header must say so.
    assert result["pass_hat_k_excluded"] == 2
    # Below the interval floor the header shows pooled counts, sent as such.
    assert (result["trials_passed"], result["trials_evaluated"]) == (7, 8)
    assert result["pass_rate_interval"] is None
    rows = {row["scenario_key"]: row for row in result["rows"]}
    assert (rows["pass-error"]["passed"], rows["pass-error"]["evaluated"]) == (2, 2)
    # An errored trial next to passes is not a pass: the scenario is flaky.
    assert rows["pass-error"]["verdict"] == "flaky"
    assert rows["all-error"]["verdict"] == "not_scored"
    assert [one["call_execution_id"] for one in rows["two-of-three"]["trials"]] == [
        "call-3",
        "call-4",
        "call-5",
    ]
    assert (
        result["consistent_pass"],
        result["flaky"],
        result["scenarios_failed"],
        result["not_scored"],
    ) == (1, 2, 0, 1)
    assert result["scenario_pass_rate"] == 33.33


@pytest.mark.parametrize(
    ("calls", "trials"),
    [
        # k = 1: pass^k would only repeat pass^1.
        ([("a", "A", "passed"), ("b", "B", "failed")], 1),
        # Uneven trial counts: no single k to report.
        (
            [
                ("a", "A", "passed"),
                ("a", "A", "passed"),
                ("b", "B", "passed"),
            ],
            2,
        ),
    ],
)
def test_pass_hat_k_needs_one_shared_k_above_one(calls, trials):
    result = _reliability(calls, trials=trials)
    assert result["pass_hat_k"] is None
    assert result["pass_hat_1"] is not None


def test_fifty_scenarios_at_k_three_report_an_interval():
    calls = [
        (f"s{index}", f"S{index}", "passed" if index % 4 or trial else "failed")
        for index in range(50)
        for trial in range(3)
    ]
    result = _reliability(calls, trials=3)
    assert result["k"] == 3
    interval = result["pass_rate_interval"]
    assert interval["scenarios"] == 50
    assert interval["low"] < result["pass_hat_1"] < interval["high"]


def test_not_scored_cause_set_only_when_every_trial_shares_known_fixed_code():
    from simulate.services.run_results_v3 import _FIXED_FAILURE_REASONS

    expected = _FIXED_FAILURE_REASONS["voice_dispatch_unacknowledged"]

    all_voice = _reliability(
        [
            ("s1", "S1", "error", "voice_dispatch_unacknowledged", True),
            ("s2", "S2", "error", "voice_dispatch_unacknowledged", True),
        ],
        trials=1,
        ended=True,
    )
    assert all_voice["scenario_pass_rate"] is None
    assert all_voice["not_scored_cause"] == expected

    mixed_codes = _reliability(
        [
            ("s1", "S1", "error", "voice_dispatch_unacknowledged", True),
            ("s2", "S2", "error", "other_error", True),
        ],
        trials=1,
        ended=True,
    )
    assert mixed_codes["not_scored_cause"] is None

    mixed_with_none = _reliability(
        [
            ("s1", "S1", "error", "voice_dispatch_unacknowledged", True),
            ("s2", "S2", "error", None, True),
        ],
        trials=1,
        ended=True,
    )
    assert mixed_with_none["not_scored_cause"] is None

    some_scored = _reliability(
        [
            ("s1", "S1", "passed", None),
            ("s2", "S2", "error", "voice_dispatch_unacknowledged", True),
        ],
        trials=1,
        ended=True,
    )
    assert some_scored["not_scored_cause"] is None

    unknown_code = _reliability(
        [("s1", "S1", "error", "some_unknown_code", True)],
        trials=1,
        ended=True,
    )
    assert unknown_code["not_scored_cause"] is None

    empty = _reliability([], trials=1, ended=True)
    assert empty["not_scored_cause"] is None


@pytest.mark.django_db
def test_build_run_reliability_db_query_sets_not_scored_cause_from_receipt_code(
    organization, workspace
):
    """Exercises the real Postgres KT('call_metadata__hosted_harness_receipt__failure__code')
    annotation end-to-end via build_run_reliability."""
    import uuid
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import (
        CallExecution,
        HostedHarnessJob,
        HostedHarnessScenario,
        RunTest,
        Scenarios,
        TestExecution,
    )
    from simulate.services.run_results_v3 import _FIXED_FAILURE_REASONS
    from simulate.services.run_results_v3_queries import build_run_reliability

    run_test = RunTest.no_workspace_objects.create(
        name="Voice reliability DB run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="Voice reliability scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        trials=1,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        test_execution=execution,
        name="voice-reliability-env",
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=3,
        payload={"source": {"kind": "github"}, "metadata": {}},
    )
    for key in ("s1", "s2"):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            call_metadata={
                "harness_scenario_key": key,
                "harness_outcome_status": "error",
                "hosted_harness_receipt": {
                    "failure": {
                        "code": "voice_dispatch_unacknowledged",
                        "message": "voice_dispatch_unacknowledged: agent never joined",
                    }
                },
            },
        )
        HostedHarnessScenario.objects.create(
            job=job,
            scenario_key=key,
            call_execution=call,
        )

    reliability = build_run_reliability(execution)
    assert reliability["scenario_pass_rate"] is None
    assert (
        reliability["not_scored_cause"]
        == _FIXED_FAILURE_REASONS["voice_dispatch_unacknowledged"]
    )

    # Adding a call with a different failure code clears not_scored_cause.
    other_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_metadata={
            "harness_scenario_key": "s3",
            "harness_outcome_status": "error",
            "hosted_harness_receipt": {
                "failure": {"code": "other_failure", "message": "boom"}
            },
        },
    )
    HostedHarnessScenario.objects.create(
        job=job,
        scenario_key="s3",
        call_execution=other_call,
    )
    assert build_run_reliability(execution)["not_scored_cause"] is None
