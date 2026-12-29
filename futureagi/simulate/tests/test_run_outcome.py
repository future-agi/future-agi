"""A run's verdict and pass rate: the one rule every run and summary payload reports."""

from __future__ import annotations

import pytest

from simulate.services.run_outcome import (
    OutcomeCounts,
    outcome_fields,
    pass_rate,
    run_outcome,
)


def _counts(passed=0, failed=0, errored=0, skipped=0, no_score=0) -> OutcomeCounts:
    return {
        "passed": passed,
        "failed": failed,
        "errored": errored,
        "skipped": skipped,
        "no_score": no_score,
    }


@pytest.mark.parametrize(
    ("status", "counts", "verdict"),
    [
        # Not ended: running, whatever its calls say.
        ("running", _counts(failed=3), "running"),
        ("pending", _counts(), "running"),
        ("evaluating", _counts(passed=2), "running"),
        ("cancelling", _counts(passed=2), "running"),
        # Stopped: cancelled, not a failure.
        ("cancelled", _counts(failed=1), "cancelled"),
        # Completed with only unscored calls: no score.
        ("completed", _counts(no_score=2), "no_score"),
        # A passed call scores the run.
        ("completed", _counts(passed=1, no_score=2), "passed"),
        ("completed", _counts(passed=3), "passed"),
        # An empty completed run passes, as the runs list has always read it.
        ("completed", _counts(), "passed"),
        # Failed and skipped calls count against the grade, infrastructure errors do not.
        ("completed", _counts(passed=3, failed=1), "failed"),
        ("completed", _counts(passed=3, errored=1), "passed"),
        ("completed", _counts(errored=1), "no_score"),
        ("completed", _counts(skipped=1, no_score=2), "failed"),
        # A run that ended failed is a failure even with nothing failed.
        ("failed", _counts(passed=2), "failed"),
        # The lifecycle is read case-insensitively: the runs list titles it.
        ("Completed", _counts(no_score=1), "no_score"),
    ],
)
def test_the_verdict(status, counts, verdict):
    assert run_outcome(status=status, counts=counts)["outcome_status"] == verdict


@pytest.mark.parametrize(
    ("passed", "base", "rate"),
    [
        (0, 0, None),
        (3, 3, 100),
        (0, 4, 0),
        (2, 3, 67),
        # Half rounds up, as the clients rounded it.
        (1, 8, 13),
        (57, 200, 29),
    ],
)
def test_the_pass_rate_rounds_half_up(passed, base, rate):
    assert pass_rate(passed=passed, base=base) == rate


def test_skips_count_against_the_rate_but_errors_and_unscored_calls_do_not():
    outcome = run_outcome(
        status="completed",
        counts=_counts(passed=2, failed=1, errored=1, skipped=1, no_score=5),
    )

    assert (outcome["pass_rate"], outcome["scored"]) == (50, 4)


def _tally(by_status, no_score_by_status=None):
    return {"by_status": by_status, "no_score_by_status": no_score_by_status or {}}


def test_environment_faults_are_reported_apart_from_agent_grades():
    fields = outcome_fields(
        status="completed",
        receipts=_tally({"passed": 8, "errored": 2}),
        calls=None,
    )

    assert fields == {
        "outcome_passed": 8,
        "outcome_failed": 0,
        "outcome_errored": 2,
        "outcome_skipped": 0,
        "outcome_cancelled": 0,
        "outcome_no_score": 0,
        "outcome_status": "passed",
        "pass_rate": 100,
        "scored": 8,
    }


def test_a_passed_receipt_whose_call_has_no_score_is_counted_but_not_scored():
    fields = outcome_fields(
        status="completed",
        receipts=_tally({"no_score": 3}, {"no_score": 3}),
        calls=None,
    )

    assert (
        fields["outcome_passed"],
        fields["outcome_no_score"],
        fields["outcome_status"],
        fields["pass_rate"],
        fields["scored"],
    ) == (0, 3, "no_score", None, 0)


def test_the_runs_list_judges_a_run_without_receipts_by_its_calls():
    fields = outcome_fields(
        status="completed", receipts=None, calls={"completed": 3, "failed": 1}
    )

    assert fields == {
        "outcome_passed": None,
        "outcome_failed": None,
        "outcome_errored": None,
        "outcome_skipped": None,
        "outcome_cancelled": None,
        "outcome_no_score": None,
        "outcome_status": "failed",
        "pass_rate": 75,
        "scored": 4,
    }


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled", "running"])
def test_a_summary_row_without_receipts_has_no_verdict_and_no_rate(status):
    fields = outcome_fields(status=status, receipts=None, calls=None)

    assert (fields["outcome_status"], fields["pass_rate"], fields["scored"]) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("calls", "environment_errors", "receipts", "no_score_receipts"),
    [
        ({"passed": 2}, 0, {"passed": 2}, {}),
        ({"passed": 1, "error": 2}, 1, {"passed": 1, "errored": 1, "failed": 1}, {}),
        # An ordinary error is a graded failure, unlike a proven environment fault.
        ({"passed": 1, "error": 1}, 0, {"passed": 1, "failed": 1}, {}),
        ({"passed": 1, "inconclusive": 1}, 0, {"passed": 1, "skipped": 1}, {}),
        ({"no_score": 2}, 0, {"no_score": 2}, {"no_score": 2}),
        ({"passed": 1, "failed": 1}, 0, {"passed": 1, "failed": 1}, {}),
    ],
)
def test_the_analytics_and_runs_list_mappers_agree_on_a_run(
    calls, environment_errors, receipts, no_score_receipts
):
    from simulate.services.run_outcome import call_outcome_counts, receipt_counts

    from_calls = run_outcome(
        status="completed",
        counts=call_outcome_counts(calls, environment_errors=environment_errors),
    )
    from_receipts = run_outcome(
        status="completed",
        counts=receipt_counts(
            {"by_status": receipts, "no_score_by_status": no_score_receipts}
        ),
    )

    assert from_calls == from_receipts


def test_receipt_outcome_with_evals_reflects_required_eval_verdicts():
    from types import SimpleNamespace

    from simulate.services.run_outcome import NO_SCORE, _receipt_outcome_with_evals
    from simulate.services.run_results_v3_scoring import (
        EvalScoringSpec,
        LiveEval,
        LiveEvals,
    )

    req_spec = EvalScoringSpec("percentage", 0.7, False, {})
    opt_spec = EvalScoringSpec("pass_fail", 0.5, False, {})
    live = LiveEvals(
        {
            "req": LiveEval(SimpleNamespace(id="req"), req_spec),
            "opt": LiveEval(SimpleNamespace(id="opt"), opt_spec),
        }
    )
    required_ids = frozenset({"req"})

    # Required eval below pass_threshold fails a passed receipt.
    assert _receipt_outcome_with_evals(
        outcome="passed",
        call_outcome="passed",
        call_status="completed",
        eval_outputs={"req": {"status": "completed", "output": 0.4}},
        live_evals=live,
        required_ids=required_ids,
        by_required=True,
    ) == ("failed", False)

    # Required eval failure also overrides a no_score receipt and removes it from no_score.
    assert _receipt_outcome_with_evals(
        outcome=NO_SCORE,
        call_outcome=NO_SCORE,
        call_status="completed",
        eval_outputs={"req": {"status": "completed", "output": 0.2}},
        live_evals=live,
        required_ids=required_ids,
        by_required=True,
    ) == ("failed", False)

    # Optional eval failure does not override a passed receipt when by_required is active.
    assert _receipt_outcome_with_evals(
        outcome="passed",
        call_outcome="passed",
        call_status="completed",
        eval_outputs={
            "req": {"status": "completed", "output": 0.9},
            "opt": {"status": "completed", "output": "Failed"},
        },
        live_evals=live,
        required_ids=required_ids,
        by_required=True,
    ) == ("passed", False)

    # Errored or skipped required eval downgrades a passed receipt to skipped (inconclusive).
    for status_value in ("failed", "error", "skipped"):
        assert _receipt_outcome_with_evals(
            outcome="passed",
            call_outcome="passed",
            call_status="completed",
            eval_outputs={"req": {"status": status_value, "output": None}},
            live_evals=live,
            required_ids=required_ids,
            by_required=True,
        ) == ("skipped", False)

    # Withheld no_score receipt stays skipped (inconclusive) even when a required eval passed.
    assert _receipt_outcome_with_evals(
        outcome=NO_SCORE,
        call_outcome=NO_SCORE,
        call_status="completed",
        eval_outputs={"req": {"status": "completed", "output": 0.9}},
        live_evals=live,
        required_ids=required_ids,
        by_required=True,
        withheld=True,
    ) == ("skipped", False)

    # Legacy / optional-only runs (by_required=False or no required_ids) are untouched.
    assert _receipt_outcome_with_evals(
        outcome="passed",
        call_outcome="passed",
        call_status="completed",
        eval_outputs={"opt": {"status": "completed", "output": "Failed"}},
        live_evals=live,
        required_ids=frozenset(),
        by_required=False,
    ) == ("passed", False)

    # Worker-subject eval outputs are ignored for the call's verdict.
    assert _receipt_outcome_with_evals(
        outcome="passed",
        call_outcome="passed",
        call_status="completed",
        eval_outputs={
            "req": {
                "status": "completed",
                "output": 0.1,
                "subject": "worker:lookup",
            }
        },
        live_evals=live,
        required_ids=required_ids,
        by_required=True,
    ) == ("passed", False)


@pytest.mark.django_db
def test_run_summaries_and_executions_list_reflect_required_eval_failures(
    settings, auth_client, organization, workspace
):
    from datetime import timedelta
    from uuid import uuid4

    from django.utils import timezone

    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import (
        CallExecution,
        HostedHarnessAttempt,
        HostedHarnessExecution,
        HostedHarnessReceipt,
        HostedHarnessScenario,
        Scenarios,
        SimulateEvalConfig,
    )
    from simulate.services.harness_environment import run_summaries
    from simulate.tests.test_agent_overview_api import (
        _agent,
        _environment,
        _execution,
        _job,
    )

    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    agent = _agent(organization, workspace, "Policy Agent")
    environment = _environment(agent, 1)
    execution = _execution(environment.run_test, 10)
    job = _job(
        environment.run_test, minutes=10, environment=environment, execution=execution
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    scenario = Scenarios.objects.create(
        name="Refund policy",
        source="seed",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    req_template = EvalTemplate.objects.create(
        name="Required Policy",
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )
    opt_template = EvalTemplate.objects.create(
        name="Optional Tone",
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )
    req_cfg = SimulateEvalConfig.objects.create(
        name="Required Policy",
        run_test=environment.run_test,
        eval_template=req_template,
        config={"required": True},
        mapping={"conversation": "transcript"},
    )
    opt_cfg = SimulateEvalConfig.objects.create(
        name="Optional Tone",
        run_test=environment.run_test,
        eval_template=opt_template,
        config={"required": False},
        mapping={"conversation": "transcript"},
    )

    # All 3 harness receipts passed; required eval passes on 1 (even with optional failing)
    # and fails on 2.
    eval_cases = [
        ("case-pass", "Passed", "Failed"),
        ("case-fail-1", "Failed", "Passed"),
        ("case-fail-2", "Failed", "Passed"),
    ]
    for idx, (key, req_out, opt_out) in enumerate(eval_cases, start=1):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"harness_outcome_status": "passed"},
            eval_outputs={
                str(req_cfg.id): {
                    "status": "completed",
                    "output_type": "Pass/Fail",
                    "output": req_out,
                },
                str(opt_cfg.id): {
                    "status": "completed",
                    "output_type": "Pass/Fail",
                    "output": opt_out,
                },
            },
        )
        reg = HostedHarnessScenario.objects.create(
            job=job, scenario_key=key, number=idx
        )
        alloc = HostedHarnessExecution.objects.create(
            job=job,
            source_scenario=reg,
            execution_key=key,
            trial_index=1,
            call_execution=call,
        )
        HostedHarnessReceipt.objects.create(
            job=job,
            attempt=attempt,
            scenario=reg,
            execution=alloc,
            attempt_number=1,
            digest=f"sha256:{uuid4().hex}{uuid4().hex}",
            status="passed",
            body={"status": "passed"},
        )

    summary = run_summaries([execution])[execution.id]
    assert summary["graded_passed"] == 1
    assert summary["graded_measured"] == 3
    assert summary["outcome_passed"] == 1
    assert summary["outcome_failed"] == 2
    assert summary["outcome_status"] == "failed"
    assert summary["pass_rate"] == 33
    assert summary["scored"] == 3

    listed_resp = auth_client.get(
        f"/simulate/run-tests/{environment.run_test_id}/executions/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert listed_resp.status_code == 200, listed_resp.content
    [row] = listed_resp.json()["results"]
    assert row["graded_passed"] == 1
    assert row["graded_measured"] == 3
    assert row["outcome_passed"] == 1
    assert row["outcome_failed"] == 2
    assert row["outcome_status"] == "failed"
    assert row["pass_rate"] == 33
    assert row["scored"] == 3


@pytest.mark.django_db
def test_receipt_outcome_counts_leaves_optional_only_runs_unchanged(
    settings, organization, workspace
):
    from datetime import timedelta
    from uuid import uuid4

    from django.utils import timezone

    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import (
        CallExecution,
        HostedHarnessAttempt,
        HostedHarnessExecution,
        HostedHarnessReceipt,
        HostedHarnessScenario,
        Scenarios,
        SimulateEvalConfig,
    )
    from simulate.services.run_outcome import receipt_outcome_counts
    from simulate.tests.test_agent_overview_api import (
        _agent,
        _environment,
        _execution,
        _job,
    )

    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    agent = _agent(organization, workspace, "Optional Only Agent")
    environment = _environment(agent, 1)
    execution = _execution(environment.run_test, 10)
    job = _job(
        environment.run_test, minutes=10, environment=environment, execution=execution
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    scenario = Scenarios.objects.create(
        name="Optional tone check",
        source="seed",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )
    opt_template = EvalTemplate.objects.create(
        name="Optional Tone Only",
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )
    opt_cfg = SimulateEvalConfig.objects.create(
        name="Optional Tone Only",
        run_test=environment.run_test,
        eval_template=opt_template,
        config={"required": False},
        mapping={"conversation": "transcript"},
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={"harness_outcome_status": "passed"},
        eval_outputs={
            str(opt_cfg.id): {
                "status": "completed",
                "output_type": "Pass/Fail",
                "output": "Failed",
            }
        },
    )
    reg = HostedHarnessScenario.objects.create(job=job, scenario_key="opt-1", number=1)
    alloc = HostedHarnessExecution.objects.create(
        job=job,
        source_scenario=reg,
        execution_key="opt-1",
        trial_index=1,
        call_execution=call,
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=reg,
        execution=alloc,
        attempt_number=1,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        status="passed",
        body={"status": "passed"},
    )

    tally = receipt_outcome_counts([job.pk], jobs=[job])[job.pk]
    assert tally["by_status"] == {"passed": 1}
    assert tally["no_score_by_status"] == {}
