"""Tests aligning non-hosted-environment error outcomes across scenario rollups."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone

from simulate.services.run_compare_page import _scenario_result, build_compare_page
from simulate.services.run_reliability_v3 import (
    build_reliability,
    call_rollups,
    rollup_trial_outcome,
    run_scenario_totals,
    scenario_rollup,
    scenario_trials,
    stopped_skip,
)
from simulate.services.run_results_v3_page import (
    RUN_VERDICTS_SHAPE,
    SCENARIOS_SHAPE,
    scenario_page,
)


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
    # v7/v4: skips in a stopped run roll up as not scored (after #13367's v6/v3).
    assert SCENARIOS_SHAPE.startswith("scenarios:v7:")
    assert RUN_VERDICTS_SHAPE.startswith("run-verdicts:v4:")


def test_scenario_page_counts_non_hosted_errors_as_failed():
    def _row(call_id: str, ref: str, outcome: str, env_error: bool) -> dict:
        return {
            "id": call_id,
            "result_scenario_ref": ref,
            "result_scenario_name": ref,
            "result_goal": f"goal-{ref}",
            "result_trial_index": 1,
            "result_outcome": outcome,
            "result_environment_error": env_error,
            "duration_seconds": 10.0,
            "result_latency_ms": 200.0,
            "result_turn_count": 2,
            "result_tokens": 100,
            "result_cost_cents": 1,
        }

    rows = [
        _row("call-pass", "sc-pass", "passed", False),
        _row("call-err", "sc-err", "error", False),
        _row("call-env", "sc-env", "error", True),
    ]
    page = scenario_page(
        {"execution_rows": rows, "rows": rows},
        {"page": 1, "page_size": 50, "filters": {}, "ordering": "-started_at"},
        [],
        ended=True,
    )

    by_key = {row["scenario_key"]: row for row in page["scenarios"]}
    assert by_key["sc-pass"]["result"] == "passed"
    assert by_key["sc-err"]["result"] == "failed"
    assert by_key["sc-err"]["trials_scored"] == 1
    assert by_key["sc-err"]["trials"][0]["outcome"] == "error"
    assert by_key["sc-env"]["result"] == "not_scored"
    assert by_key["sc-env"]["trials_scored"] == 0
    assert page["result_counts"]["passed"] == 1
    assert page["result_counts"]["failed"] == 1
    assert page["result_counts"]["not_scored"] == 1


def test_compare_scenario_result_counts_non_hosted_errors_as_failed():
    facts = {
        "call-err": {"trial_index": 1},
        "call-env": {"trial_index": 1},
    }
    values = {
        "call-err": {
            "result_outcome": "error",
            "result_environment_error": False,
        },
        "call-env": {
            "result_outcome": "error",
            "result_environment_error": True,
        },
    }

    non_env = _scenario_result(["call-err"], facts, values, ended=True)
    assert non_env["result"] == "failed"
    assert non_env["trials_passed"] == 0
    assert non_env["trials_scored"] == 1
    assert non_env["cause_call"] == "call-err"

    env_err = _scenario_result(["call-env"], facts, values, ended=True)
    assert env_err["result"] == "not_scored"
    assert env_err["trials_passed"] == 0
    assert env_err["trials_scored"] == 0


def test_build_reliability_counts_non_hosted_errors_as_failed_verdict():
    queryset = MagicMock()
    rows = queryset.order_by.return_value.annotate.return_value.values_list
    rows.return_value.iterator.return_value = iter(
        [
            ("call-1", "sc-pass", "Pass", "passed", 1, True, None, False),
            (
                "call-2",
                "sc-err",
                "Non-hosted error",
                "error",
                1,
                True,
                "voice_dispatch_unacknowledged",
                False,
            ),
            ("call-3", "sc-env", "Hosted env error", "error", 1, True, None, True),
        ]
    )

    reliability = build_reliability(queryset, trials=1, ended=True)

    assert reliability["consistent_pass"] == 1
    assert reliability["scenarios_failed"] == 1
    assert reliability["not_scored"] == 1
    assert reliability["scenario_pass_rate"] == 50.0
    assert reliability["pass_hat_1"] == 100.0
    assert reliability["trials_passed"] == 1
    assert reliability["trials_evaluated"] == 1
    assert reliability["inconclusive"] == 2

    by_key = {row["scenario_key"]: row for row in reliability["rows"]}
    assert by_key["sc-err"]["verdict"] == "failed"
    assert by_key["sc-err"]["error"] == 1
    assert by_key["sc-err"]["evaluated"] == 0
    assert by_key["sc-err"]["pass_rate"] is None
    assert by_key["sc-err"]["trials"][0]["outcome"] == "error"
    assert by_key["sc-env"]["verdict"] == "not_scored"
    assert by_key["sc-env"]["error"] == 1
    assert by_key["sc-env"]["evaluated"] == 0
    assert by_key["sc-env"]["pass_rate"] is None


@pytest.mark.django_db
def test_db_surfaces_agree_on_non_hosted_errored_calls(organization, workspace):
    from simulate.models import (
        CallExecution,
        HostedHarnessJob,
        HostedHarnessScenario,
        RunTest,
        Scenarios,
        TestExecution,
    )
    from simulate.services.run_results_v3_queries import (
        build_run_reliability,
        run_calls_queryset,
    )
    from simulate.services.run_results_v3_scan import scan_run_verdicts
    from simulate.services.run_results_v3_scoring import live_eval_specs_by_run_test
    from simulate.tests.test_rl_env_and_agent_list_perf import _sql_reference_rollup
    from simulate.views.run_results_v3 import _csv_rows_from_queryset

    run_test = RunTest.no_workspace_objects.create(
        name="Error rollup parity run",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Error rollup scenario",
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
        name="error-rollup-env",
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

    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "sc-pass",
            "harness_outcome_status": "passed",
        },
    )
    non_hosted_err = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_metadata={"harness_scenario_key": "sc-err"},
    )
    hosted_env_err = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_metadata={
            "harness_scenario_key": "sc-env-err",
            "harness_outcome_status": "error",
        },
    )
    HostedHarnessScenario.objects.create(
        job=job,
        scenario_key="sc-env-err",
        call_execution=hosted_env_err,
    )

    # 1) scan_run_verdicts + SQL reference rollup
    specs = live_eval_specs_by_run_test({run_test.id})
    scanned = scan_run_verdicts([execution], specs)[execution.id]
    reference = _sql_reference_rollup(execution)
    assert scanned["scenario_counts"] == reference["scenario_counts"]
    assert scanned["scenario_counts"]["scenarios_passed"] == 1
    assert scanned["scenario_counts"]["scenarios_failed"] == 1
    assert scanned["scenario_counts"]["scenarios_not_scored"] == 1
    assert scanned["scenario_counts"]["scenario_pass_rate"] == 50.0
    assert scanned["scenario_outcomes"]["sc-err"] == ["error"]
    assert scanned["scenario_outcomes"]["sc-env-err"] == ["error"]

    # 2) call_rollups
    rollups = call_rollups(run_calls_queryset(execution), ended=True)
    assert rollups[str(non_hosted_err.id)]["result"] == "failed"
    assert rollups[str(non_hosted_err.id)]["trials_scored"] == 1
    assert rollups[str(hosted_env_err.id)]["result"] == "not_scored"
    assert rollups[str(hosted_env_err.id)]["trials_scored"] == 0

    # 3) CSV export
    csv_lines = _csv_rows_from_queryset(execution, run_calls_queryset(execution))
    csv_text = "".join(csv_lines)
    csv_rows = {row["call_id"]: row for row in csv.DictReader(io.StringIO(csv_text))}
    assert csv_rows[str(non_hosted_err.id)]["scenario_result"] == "failed"
    assert csv_rows[str(non_hosted_err.id)]["trials_scored"] == "1"
    assert csv_rows[str(non_hosted_err.id)]["outcome"] == "Error"
    assert csv_rows[str(hosted_env_err.id)]["scenario_result"] == "not_scored"
    assert csv_rows[str(hosted_env_err.id)]["trials_scored"] == "0"

    # 4) Reliability panel
    reliability = build_run_reliability(execution)
    assert reliability["consistent_pass"] == 1
    assert reliability["scenarios_failed"] == 1
    assert reliability["not_scored"] == 1
    assert reliability["scenario_pass_rate"] == 50.0
    assert reliability["pass_hat_1"] == 100.0
    assert reliability["trials_passed"] == scanned["trial_pass"]["trials_passed"]
    assert reliability["trials_evaluated"] == scanned["trial_pass"]["trials_evaluated"]
    assert reliability["inconclusive"] == scanned["trial_pass"]["trials_inconclusive"]
    rel_rows = {row["scenario_key"]: row for row in reliability["rows"]}
    assert rel_rows["sc-err"]["verdict"] == "failed"
    assert rel_rows["sc-err"]["error"] == 1
    assert rel_rows["sc-err"]["evaluated"] == 0
    assert rel_rows["sc-err"]["pass_rate"] is None
    assert rel_rows["sc-env-err"]["verdict"] == "not_scored"
    assert rel_rows["sc-env-err"]["error"] == 1
    assert rel_rows["sc-env-err"]["evaluated"] == 0
    assert rel_rows["sc-env-err"]["pass_rate"] is None

    # 5) Compare page
    compare = build_compare_page(
        [execution],
        {"page": 1, "page_size": 50, "filters": {}},
        {str(execution.id): {}},
    )
    run_summary = compare["runs"][0]
    assert run_summary["scenario_pass_rate"] == 50.0
    assert run_summary["scenario_result_counts"]["passed"] == 1
    assert run_summary["scenario_result_counts"]["failed"] == 1
    assert run_summary["scenario_result_counts"]["not_scored"] == 1
    compare_rows = {row["scenario_key"]: row for row in compare["rows"]}
    err_result = compare_rows["sc-err"]["results"][str(execution.id)]
    env_result = compare_rows["sc-env-err"]["results"][str(execution.id)]
    assert err_result["result"] == "failed"
    assert err_result["trials_scored"] == 1
    assert env_result["result"] == "not_scored"
    assert env_result["trials_scored"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("run_status", "skipped_rollup", "expect_failed", "expect_not_scored"),
    [
        # A run that finished: a harness skip with no hosted-environment cause is
        # a real failure of the scenario (the rule this file pins).
        ("completed", "failed", ["sc-err", "sc-skipped"], ["sc-env-err"]),
        # A run the user stopped: the skip was the stop cutting the scenario off,
        # so it is not scored; a real error in the same run still fails.
        ("cancelled", "error", ["sc-err"], ["sc-env-err", "sc-skipped"]),
    ],
)
def test_rerun_keys_matches_reliability_failed_and_not_scored_counts(
    organization,
    workspace,
    run_status,
    skipped_rollup,
    expect_failed,
    expect_not_scored,
):
    from simulate.models import (
        CallExecution,
        HostedHarnessJob,
        HostedHarnessScenario,
        RunTest,
        Scenarios,
        TestExecution,
    )
    from simulate.services.harness_provider import _rerun_keys
    from simulate.services.run_results_v3_queries import build_run_reliability
    from simulate.services.run_results_v3_scan import scan_run_verdicts
    from simulate.services.run_results_v3_scoring import live_eval_specs_by_run_test

    run_test = RunTest.no_workspace_objects.create(
        name="Rerun failed parity run",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Rerun failed scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=run_status,
        trials=1,
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        test_execution=execution,
        name="rerun-failed-env",
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=4,
        payload={"source": {"kind": "github"}, "metadata": {}},
    )

    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata={
            "harness_scenario_key": "sc-pass",
            "harness_outcome_status": "passed",
        },
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_metadata={"harness_scenario_key": "sc-err"},
    )
    skipped_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.CANCELLED,
        call_metadata={
            "harness_scenario_key": "sc-skipped",
            "harness_outcome_status": "skipped",
        },
    )
    HostedHarnessScenario.objects.create(
        job=job,
        scenario_key="sc-skipped",
        call_execution=skipped_call,
    )
    hosted_env_err = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_metadata={
            "harness_scenario_key": "sc-env-err",
            "harness_outcome_status": "error",
        },
    )
    HostedHarnessScenario.objects.create(
        job=job,
        scenario_key="sc-env-err",
        call_execution=hosted_env_err,
    )

    specs = live_eval_specs_by_run_test({run_test.id})
    scanned = scan_run_verdicts([execution], specs)[execution.id]
    assert scanned["scenario_outcomes"]["sc-skipped"] == ["error"]
    assert scanned["scenario_rollup_outcomes"]["sc-skipped"] == [skipped_rollup]
    assert scanned["scenario_rollup_outcomes"]["sc-err"] == ["failed"]
    assert scanned["scenario_rollup_outcomes"]["sc-env-err"] == ["error"]

    reliability = build_run_reliability(execution)
    rel_failed = sorted(
        row["scenario_key"] for row in reliability["rows"] if row["verdict"] == "failed"
    )
    rel_not_scored = sorted(
        row["scenario_key"]
        for row in reliability["rows"]
        if row["verdict"] == "not_scored"
    )

    failed_pick = _rerun_keys(job, "failed")
    not_scored_pick = _rerun_keys(job, "not_scored")

    assert failed_pick == expect_failed
    assert failed_pick == rel_failed
    assert len(failed_pick) == reliability["scenarios_failed"] == len(expect_failed)
    assert not_scored_pick == expect_not_scored
    assert not_scored_pick == rel_not_scored
    assert len(not_scored_pick) == reliability["not_scored"] == len(
        expect_not_scored
    )


@pytest.mark.parametrize(
    ("outcome", "harness_status", "run_status", "expected"),
    [
        # Skipped because the user stopped the run: never a failure.
        ("error", "skipped", "cancelled", True),
        ("error", "skipped", "cancelling", True),
        ("error", "inconclusive", "cancelled", True),
        # The same skip in a run that was not stopped keeps the failed rule.
        ("error", "skipped", "completed", False),
        ("error", "skipped", "failed", False),
        # A real error in a stopped run is still an error, not a stop skip.
        ("error", "error", "cancelled", False),
        ("error", None, "cancelled", False),
        ("cancelled", "skipped", "cancelled", False),
    ],
)
def test_stopped_skip_is_only_a_skip_in_a_stopped_run(
    outcome, harness_status, run_status, expected
):
    assert stopped_skip(outcome, harness_status, run_status) is expected


def test_stopped_skip_rolls_up_not_scored_while_a_real_error_still_fails():
    assert rollup_trial_outcome("error", stopped_skip=True) == "error"
    assert rollup_trial_outcome("error") == "failed"
    assert rollup_trial_outcome("error", environment_error=True) == "error"
    trials = scenario_trials([("a", "0", "error")])
    assert (
        scenario_rollup(trials, ended=True, rollup_outcomes=["error"])["result"]
        == "not_scored"
    )
    assert (
        scenario_rollup(trials, ended=True, rollup_outcomes=["failed"])["result"]
        == "failed"
    )
