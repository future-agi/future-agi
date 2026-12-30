"""Regression tests for call-row evaluation outcomes."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection

from simulate.models import CallExecution
from simulate.services.run_results_v3 import (
    _eval_outcome,
    call_outcome,
    eval_rows,
    sub_goal_entries,
)
from simulate.services.run_results_v3_queries import (
    _configured_eval_verdict,
    run_calls_queryset,
)
from simulate.services.run_results_v3_scoring import (
    EvalScoringSpec,
    judge_stored_eval,
    resolve_eval_scoring_spec,
)

# A finished two-call Run, for the runs list counts.
from simulate.tests.test_rerun_calls_in_run import calls, finished_run  # noqa: F401


def _config(output_type: str, *, required: bool = False):
    template = SimpleNamespace(
        output_type_normalized=output_type,
        choice_scores=None,
        config={"output": "Pass/Fail" if output_type == "pass_fail" else "score"},
        pass_threshold=0.5,
    )
    return SimpleNamespace(
        eval_template=template, config={"reverse_output": True, "required": required}
    )


def test_score_compilation_is_scoped_to_expression_and_resolved_alias():
    from simulate.services import run_results_v3_queries as queries

    query = CallExecution.objects.all().query
    compiler = query.get_compiler(connection=connection)
    score = queries._eval_score("eval-1").resolve_expression(query)
    table = CallExecution._meta.db_table
    with patch.object(
        queries, "_expanded_eval_score", wraps=queries._expanded_eval_score
    ) as expand:
        sql, params = compiler.compile(score)
        expected_params = list(params)
        params.append("must not leak into the next compilation")
        assert compiler.compile(score.copy()) == (sql, expected_params)
        assert expand.call_count == 1

        aliased_sql, aliased_params = compiler.compile(
            score.relabeled_clone({table: "other_call"})
        )
        assert '"other_call"."eval_outputs"' in aliased_sql
        assert aliased_params == expected_params
        assert expand.call_count == 2

        assert query.get_compiler(connection=connection).compile(score) == (
            sql,
            expected_params,
        )
        assert expand.call_count == 2

        fresh_score = queries._eval_score("eval-1").resolve_expression(query)
        assert query.get_compiler(connection=connection).compile(fresh_score) == (
            sql,
            expected_params,
        )
        assert expand.call_count == 3
        with patch.object(connection, "alias", "other_database"):
            assert query.get_compiler(connection=connection).compile(score) == (
                sql,
                expected_params,
            )
        assert expand.call_count == 4
        assert query.get_compiler(connection=connection).compile(score) == (
            sql,
            expected_params,
        )
        assert expand.call_count == 4


def test_score_compilation_distinguishes_evaluators_types_and_choice_weights():
    from simulate.services import run_results_v3_queries as queries

    query = CallExecution.objects.all().query
    compiler = query.get_compiler(connection=connection)
    specifications = [
        ("eval-1", None),
        ("eval-2", None),
        ("eval-1", EvalScoringSpec("pass_fail", 0.5, False, {})),
        ("eval-1", EvalScoringSpec("percentage", 0.5, False, {})),
        ("eval-1", EvalScoringSpec("deterministic", 0.5, False, {"good": 0.1})),
        ("eval-1", EvalScoringSpec("deterministic", 0.5, False, {"good": 0.9})),
    ]
    original = queries._expanded_eval_score
    with patch.object(
        queries, "_expanded_eval_score", wraps=queries._expanded_eval_score
    ) as expand:
        for eval_id, spec in specifications:
            score = queries._eval_score(eval_id, spec).resolve_expression(query)
            actual = compiler.compile(score)
            expected = compiler.compile(
                original(eval_id, spec).resolve_expression(query)
            )
            assert actual == expected
            # A fresh compiler must produce exactly the same SQL and parameters.
            assert actual == query.get_compiler(connection=connection).compile(score)
        assert expand.call_count == len(specifications)


@pytest.mark.parametrize(
    ("stored_output", "expected"),
    [("Passed", "passed"), ("Failed", "failed")],
)
def test_reversed_pass_fail_uses_stored_final_verdict(
    settings, stored_output, expected
):
    config = _config("pass_fail")
    result = {
        "status": "completed",
        "output_type": "Pass/Fail",
        "output": stored_output,
    }

    assert _eval_outcome(result, config) == expected

    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": "passed"},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={"eval-1": result},
    )
    assert call_outcome(call, {"eval-1": config}) == expected
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    assert call_outcome(call, {"eval-1": config}) == expected
    required = _config("pass_fail", required=True)
    assert call_outcome(call, {"eval-1": required}) == expected
    other = {"status": "completed", "output_type": "Pass/Fail", "output": "Passed"}
    call.eval_outputs = {"eval-1": result, "eval-2": other}
    assert call_outcome(call, {"eval-1": config, "eval-2": required}) == "passed"


@pytest.mark.parametrize(
    ("required_rule", "required", "expected"),
    [
        (False, True, "inconclusive"),
        (True, False, "inconclusive"),
        (True, True, "inconclusive"),
    ],
)
def test_an_errored_required_eval_leaves_a_passed_call_inconclusive(
    settings, required_rule, required, expected
):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": "passed"},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "eval-1": {
                "status": "failed",
                "output_type": "Pass/Fail",
                "output": None,
            }
        },
    )
    config = _config("pass_fail", required=required)

    assert call_outcome(call, {"eval-1": config}) == expected


@pytest.mark.parametrize(
    ("required_rule", "required", "harness_status", "eval_status", "expected"),
    [
        (True, True, "passed", "skipped", "inconclusive"),
        (True, True, "passed", " Skipped ", "inconclusive"),
        (True, True, None, "skipped", "inconclusive"),
        (True, False, "passed", "skipped", "passed"),
        (False, True, "passed", "skipped", "passed"),
        (True, True, "passed", "pending", "passed"),
        (True, True, "failed", "skipped", "failed"),
        (True, True, "no_score", "skipped", "no_score"),
    ],
)
def test_skipped_eval_outcome_respects_required_rule(
    settings, required_rule, required, harness_status, eval_status, expected
):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
    call = SimpleNamespace(
        call_metadata=(
            {
                "harness_outcome_status": harness_status,
                "processing_skipped": eval_status.strip().lower() == "skipped",
                "processing_skip_reason": (
                    "Call transcript is unavailable, so processing was skipped."
                    if eval_status.strip().lower() == "skipped"
                    else ""
                ),
            }
            if harness_status is not None
            else {"processing_skipped": True}
        ),
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "eval-1": {
                "status": eval_status,
                "skipped": eval_status.strip().lower() == "skipped",
                "output_type": None,
                "output": None,
            },
            "opt-1": {
                "status": "completed",
                "output_type": "Pass/Fail",
                "output": "Passed",
            },
        },
    )
    configs = {
        "eval-1": _config("pass_fail", required=required),
        "opt-1": _config("pass_fail", required=False),
    }

    assert call_outcome(call, configs) == expected


def test_failed_required_eval_beats_skipped_required_eval(settings):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": "passed"},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "req-skipped": {"status": "skipped", "skipped": True, "output": None},
            "req-failed": {
                "status": "completed",
                "output_type": "Pass/Fail",
                "output": "Failed",
            },
        },
    )
    configs = {
        "req-skipped": _config("pass_fail", required=True),
        "req-failed": _config("pass_fail", required=True),
    }

    assert call_outcome(call, configs) == "failed"


@pytest.mark.parametrize(
    ("raw_score", "expected"),
    [(0.9, "failed"), (0.1, "passed")],
)
def test_reversed_raw_numeric_score_is_still_reversed(raw_score, expected):
    assert (
        _eval_outcome(
            {"status": "completed", "output_type": "score", "output": raw_score},
            _config("percentage"),
        )
        == expected
    )


@pytest.mark.parametrize(
    ("output_type", "output", "runtime", "choices", "expected", "score"),
    [
        ("pass_fail", {"failure": False}, {"reverse_output": True}, {}, "passed", 1),
        ("pass_fail", 0.3, {}, {}, "passed", 1),
        ("percentage", "0.8", {"pass_threshold": 0.7}, {}, "passed", 0.8),
        (
            "deterministic",
            ["good", "bad"],
            {"pass_threshold": 0.6},
            {"good": 1, "bad": 0},
            "failed",
            0.5,
        ),
    ],
)
def test_stored_scoring_uses_binding_configuration(
    output_type, output, runtime, choices, expected, score
):
    config = _config(output_type)
    config.config = {"run_config": runtime}
    config.eval_template.choice_scores = choices

    judgement = judge_stored_eval(
        {"status": "completed", "output": output},
        resolve_eval_scoring_spec(config),
    )

    assert judgement.outcome == expected
    assert judgement.score == score


def test_configured_verdict_query_compiles_without_database():
    config = _config("deterministic")
    config.id = "eval-1"
    config.eval_template.choice_scores = {"good": 1.0, "bad": 0.0}
    with (
        patch(
            "simulate.services.run_results_v3_scoring.SimulateEvalConfig.objects.filter"
        ) as filtered,
        patch(
            "simulate.services.run_results_v3_queries.HostedHarnessJob.all_objects.filter"
        ) as jobs,
    ):
        filtered.return_value.select_related.return_value = [config]
        jobs.return_value.values_list.return_value = []
        queryset = run_calls_queryset(SimpleNamespace(run_test_id=None), [uuid.uuid4()])

    sql = str(queryset.query)
    assert "result_scenario_key" in sql
    assert "customer_cost_cents" in sql
    assert "jsonb_path_exists" in sql


@pytest.mark.parametrize(
    "output",
    [{"score": 1.0, "choice": "Good"}, {"score": 1.0, "choices": ["Good"]}],
)
def test_formatted_choice_uses_attachment_score_override(output):
    config = _config("deterministic")
    config.eval_template.choice_scores = {"Good": 1.0}
    config.config = {
        "run_config": {"choice_scores": {"Good": 0.0}, "pass_threshold": 0.5}
    }

    judgement = judge_stored_eval(
        {"status": "completed", "output": output},
        resolve_eval_scoring_spec(config),
    )

    assert judgement.outcome == "failed"
    assert judgement.score == 0.0


@pytest.mark.parametrize(
    "output,status,expected",
    [
        ({"score": 1.0, "choice": "always"}, "completed", 1.0),
        ({"score": 80, "choice": "mostly"}, "completed", 0.8),
        ({"score": 0, "choice": "never"}, "completed", 0.0),
        ({"score": 0.5, "choices": ["a", "b"]}, "completed", 0.5),
        ({"score": "0.8"}, "completed", None),
        ({"score": True}, "completed", None),
        ({"score": None}, "completed", None),
        ({"score": {"value": 1}}, "completed", None),
        ({"choice": "always"}, "completed", None),
        ({"score": 1.0}, "error", None),
    ],
)
def test_native_choice_score_rows(output, status, expected):
    call = SimpleNamespace(
        eval_outputs={
            "native": {"source": "harness", "output": output, "status": status}
        }
    )
    assert eval_rows(call, {})[0]["score"] == expected


SCORING_PARITY_CASES = [
    ("percentage", {"score": 0.4, "choice": "sometimes"}, 0.5, {}),
    ("percentage", {"score": 80, "choice": "mostly"}, 0.5, {}),
    ("percentage", {"score": 0.5, "choices": ["a", "b"]}, 0.5, {}),
    ("pass_fail", "Failed", 0, {}),
    ("pass_fail", {"failure": True}, 0, {}),
    ("pass_fail", "Passed", 1, {}),
    ("pass_fail", "yes", 0.5, {}),
    ("pass_fail", "no", 0.5, {}),
    ("pass_fail", {"failure": "true"}, 0.5, {}),
    ("percentage", {"result": 0.8}, 0.5, {}),
    ("percentage", {"output": 0.8}, 0.5, {}),
    ("percentage", {"choice": 0.8}, 0.5, {}),
    ("percentage", {"value": 0.8}, 0.5, {}),
    ("percentage", {"score": None, "result": 0.8}, 0.5, {}),
    ("percentage", {"score": "", "result": 0.8}, 0.5, {}),
    ("percentage", {"score": "invalid", "result": 0.8}, 0.5, {}),
    ("percentage", -2, 0.5, {}),
    ("percentage", 200, 0.5, {}),
    ("percentage", " +0.8 ", 0.5, {}),
    ("percentage", "pass", 0.5, {}),
    ("deterministic", "pass", 0.5, {"pass": 0}),
    ("deterministic", {"score": 1, "choice": "pass"}, 0.5, {"pass": 0}),
    ("deterministic", ["good", "bad"], 0.5, {"good": 1, "bad": 0}),
    ("deterministic", "good", 0.5, {"good": 2}),
    ("deterministic", ["bad"], 0.5, {"bad": -2}),
    ("deterministic", [" GOOD ", "good", "bad"], 0.5, {"good": 2, "bad": -1}),
    ("deterministic", {"choices": ["good", "bad"]}, 0.5, {"good": 2, "bad": -1}),
    ("deterministic", ["unmatched"], 0.5, {"good": 1}),
    ("percentage", None, 0.5, {}),
    ("percentage", True, 0.5, {}),
    ("percentage", False, 0.5, {}),
    ("percentage", "NaN", 0.5, {}),
    ("percentage", "-Infinity", 0.5, {}),
    # Beyond float8's range: unmeasured, where SQL used to fail the cast.
    ("percentage", "1e400", 0.5, {}),
    ("percentage", "-1e400", 0.5, {}),
    ("percentage", "1e-400", 0.5, {}),
    ("percentage", "9" * 400, 0.5, {}),
    ("percentage", {"score": " 1E400 "}, 0.5, {}),
    ("pass_fail", "1e400", 0.5, {}),
    ("percentage", 10**400, 0.5, {}),
    ("percentage", "1e-300", 0.5, {}),
]


@pytest.mark.django_db
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "eval_status", ["completed", "pending", "skipped", "error", "failed"]
)
@pytest.mark.parametrize("output_type,output,threshold,choices", SCORING_PARITY_CASES)
def test_sql_scoring_matches_python(
    output_type, output, threshold, choices, reverse, eval_status
):
    config = _config(output_type)
    config.config = {"reverse_output": reverse, "pass_threshold": threshold}
    config.eval_template.choice_scores = choices
    stored = {"status": eval_status, "output": output}
    expected = judge_stored_eval(stored, resolve_eval_scoring_spec(config))
    score, passed, failed = _configured_eval_verdict("eval-1", config)
    query = CallExecution.objects.all().query
    compiler = query.get_compiler(connection=connection)
    expressions = [
        compiler.compile(expr.resolve_expression(query))
        for expr in (score, passed, failed)
    ]
    columns = ", ".join(sql for sql, _ in expressions)
    params = [param for _, values in expressions for param in values]
    table = connection.ops.quote_name(CallExecution._meta.db_table)
    # Evaluate real ORM SQL without persisting a call or requiring related fixtures.
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT {columns} FROM (SELECT %s::jsonb AS eval_outputs, 1 AS id) {table}",
            [*params, json.dumps({"eval-1": stored})],
        )
        actual_score, actual_passed, actual_failed = cursor.fetchone()
    assert actual_score == (
        pytest.approx(expected.score) if expected.score is not None else None
    )
    assert bool(actual_passed) == (expected.outcome == "passed")
    assert bool(actual_failed) == (expected.outcome == "failed")


@pytest.mark.parametrize(
    "execution_status,expected",
    [
        ("pending", "queued"),
        ("queued", "queued"),
        ("ongoing", "in_progress"),
        ("analyzing", "in_progress"),
        ("completed", "inconclusive"),
        ("failed", "error"),
        ("cancelled", "cancelled"),
    ],
)
def test_call_outcome_distinguishes_lifecycle_from_terminal_verdict(
    execution_status, expected
):
    call = SimpleNamespace(call_metadata={}, status=execution_status, eval_outputs={})
    assert call_outcome(call, {}) == expected


@pytest.mark.parametrize(
    "harness_status,expected",
    [
        # A user stop: the receipt arrives errored, the call is cancelled with ended_reason user_canceled.
        ("errored", "cancelled"),
        (None, "cancelled"),
        # A skipped scenario is stored cancelled too, but nobody stopped it.
        ("skipped", "error"),
    ],
)
def test_a_call_the_user_stopped_is_cancelled_not_an_error(harness_status, expected):
    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": harness_status},
        status=CallExecution.CallStatus.CANCELLED,
        ended_reason="user_canceled",
        eval_outputs={},
    )
    assert call_outcome(call, {}) == expected


@pytest.mark.parametrize(
    "execution_status", ["pending", "queued", "ongoing", "analyzing"]
)
def test_active_call_ignores_previous_harness_verdict(execution_status):
    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": "error"},
        status=execution_status,
        eval_outputs={},
    )
    expected = "queued" if execution_status in {"pending", "queued"} else "in_progress"
    assert call_outcome(call, {}) == expected


@pytest.mark.django_db
def test_live_eval_specs_by_run_test_reads_each_run_tests_live_evals(
    organization, workspace
):
    from model_hub.models.evals_metric import EvalTemplate
    from simulate.models import RunTest, SimulateEvalConfig
    from simulate.services.run_results_v3_scoring import live_eval_specs_by_run_test

    template = EvalTemplate.objects.create(
        name="by-run-test",
        organization=organization,
        workspace=workspace,
        config={"output": "score"},
        output_type_normalized="percentage",
        pass_threshold=0.7,
    )
    graded, other, bare = (
        RunTest.objects.create(
            name=name, organization=organization, workspace=workspace
        )
        for name in ("graded", "other", "bare")
    )
    kept = SimulateEvalConfig.objects.create(
        name="kept", eval_template=template, run_test=graded, mapping={}
    )
    SimulateEvalConfig.objects.create(
        name="removed", eval_template=template, run_test=graded, deleted=True
    )
    elsewhere = SimulateEvalConfig.objects.create(
        name="elsewhere", eval_template=template, run_test=other, mapping={}
    )

    specs = live_eval_specs_by_run_test([graded.id, other.id, bare.id])

    assert {key: list(value) for key, value in specs.items()} == {
        graded.id: [str(kept.id)],
        other.id: [str(elsewhere.id)],
        bare.id: [],
    }
    assert specs[graded.id][str(kept.id)].spec.threshold == 0.7


@pytest.mark.parametrize("harness_status", ["passed", None])
def test_a_worker_s_own_failed_check_never_fails_the_call(harness_status):
    checks = {
        "task": {
            "kind": "checkpoint",
            "name": "task",
            "output": "Passed",
            "status": "completed",
            "source": "harness",
            "output_type": "Pass/Fail",
        },
        "worker": {
            "kind": "checkpoint",
            "name": "worker check",
            "output": "Failed",
            "status": "completed",
            "source": "harness",
            "output_type": "Pass/Fail",
            "subject": "worker:order_lookup",
        },
    }
    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": harness_status}
        if harness_status
        else {},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs=checks,
    )
    assert call_outcome(call, {}) == "passed"


@pytest.mark.django_db
def test_the_runs_list_counts_a_stopped_call_as_cancelled_not_errored(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    from simulate.services.harness_environment import receipt_outcome_counts
    from simulate.tests.test_run_resume import _result

    stopped, skipped = calls
    for call, status in ((stopped, "errored"), (skipped, "skipped")):
        call.status = CallExecution.CallStatus.CANCELLED
        call.ended_reason = "user_canceled" if status == "errored" else None
        call.call_metadata = {**call.call_metadata, "harness_outcome_status": status}
        call.save(update_fields=["status", "ended_reason", "call_metadata"])
        _result(finished_run, call, status=status)

    assert receipt_outcome_counts([finished_run.id])[finished_run.id]["by_status"] == {
        "cancelled": 1,
        "skipped": 1,
    }


@pytest.mark.django_db
def test_the_runs_list_counts_a_call_stopped_before_its_receipt_as_cancelled(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    from simulate.services.harness_environment import receipt_outcome_counts

    # Neither call has a receipt: one was stopped before the guest sealed it, the other is a skipped case.
    stopped, skipped = calls
    stopped.status = CallExecution.CallStatus.CANCELLED
    stopped.call_metadata = {}
    stopped.save(update_fields=["status", "call_metadata"])
    skipped.status = CallExecution.CallStatus.CANCELLED
    skipped.call_metadata = {"harness_outcome_status": "skipped"}
    skipped.save(update_fields=["status", "call_metadata"])

    assert receipt_outcome_counts([finished_run.id])[finished_run.id]["by_status"] == {
        "cancelled": 1
    }


@pytest.mark.django_db
def test_the_runs_list_counts_a_trial_failed_only_by_unverified_checks_as_no_score_not_failed(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    from simulate.models import TestExecution
    from simulate.services.harness_environment import receipt_outcome_counts
    from simulate.services.run_outcome import receipt_counts, run_outcome
    from simulate.tests.test_run_resume import _result

    # Both receipts are sealed failed; only the second call's checks its proof never verified failed it.
    agent_failed, unverified = calls
    for call, graded in ((agent_failed, "failed"), (unverified, "no_score")):
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {**call.call_metadata, "harness_outcome_status": graded}
        call.save(update_fields=["status", "call_metadata"])
        _result(finished_run, call, status="failed")

    tally = receipt_outcome_counts([finished_run.id])[finished_run.id]
    assert tally["by_status"] == {"failed": 1, "no_score": 1}
    # Outside the pass rate: the run is judged on the agent's own failure alone, 0 of 1.
    counts = receipt_counts(tally)
    assert (counts["failed"], counts["skipped"], counts["no_score"]) == (1, 0, 1)
    outcome = run_outcome(status=TestExecution.ExecutionStatus.COMPLETED, counts=counts)
    assert (outcome["outcome_status"], outcome["scored"]) == ("failed", 1)


@pytest.mark.django_db
def test_the_runs_list_counts_a_passed_receipt_whose_call_has_no_score_as_no_score(
    finished_run,  # noqa: F811
    calls,  # noqa: F811
):
    from simulate.services.harness_environment import receipt_outcome_counts
    from simulate.tests.test_run_resume import _result

    for call in calls:
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            **call.call_metadata,
            "harness_outcome_status": "no_score",
        }
        call.save(update_fields=["status", "call_metadata"])
        _result(finished_run, call, status="passed")

    from simulate.services.run_outcome import receipt_counts

    tally = receipt_outcome_counts([finished_run.id])[finished_run.id]
    assert tally["by_status"] == {"no_score": 2}
    counts = receipt_counts(tally)
    assert (counts["passed"], counts["no_score"]) == (0, 2)


def test_a_worker_s_own_check_names_its_worker_and_the_task_s_does_not():
    task, own = sub_goal_entries(
        [
            {"name": "refund_issued", "verdict": "fail"},
            {"name": "read_only", "verdict": "fail", "subject": "worker:order_lookup"},
        ]
    )
    assert (task["subject_kind"], task.get("worker_id")) == ("task", None)
    assert (own["subject_kind"], own["worker_id"]) == ("worker", "order_lookup")
    # Shown by the worker's recorded name, else its id; a task's check by its own name.
    assert (task["display_name"], own["display_name"]) == (
        "refund_issued",
        "read_only (order_lookup)",
    )
    named = sub_goal_entries(
        [{"name": "read_only", "verdict": "fail", "subject": "worker:order_lookup"}],
        {"order_lookup": "Order-lookup worker"},
    )
    assert named[0]["display_name"] == "read_only (Order-lookup worker)"


def test_eval_rows_falls_back_to_names_map_when_eval_output_omits_name():
    eval_id = str(uuid.uuid4())
    fallback_id = str(uuid.uuid4())
    call = SimpleNamespace(
        eval_outputs={
            eval_id: {
                "source": "harness",
                "output": 0.92,
                "output_type": "numeric",
                "status": "completed",
                "reason": "Followed policy",
            },
            fallback_id: {
                "source": "harness",
                "output": 0.5,
                "output_type": "numeric",
                "status": "completed",
                "reason": "",
            },
        }
    )

    rows = eval_rows(call, {}, names={eval_id: "Policy adherence"})
    by_id = {row["id"]: row for row in rows}

    assert by_id[eval_id]["name"] == "Policy adherence"
    assert by_id[fallback_id]["name"] == fallback_id


def test_sub_goal_entries_preserve_verdict_reason_and_cited_turn():
    from simulate.types import SubGoalVerdict

    entries = sub_goal_entries(
        [
            {
                "name": "resolves_due_dates",
                "held": True,
                "reason": "Confirmed the Tuesday due date.",
                "evidence": ["transcript"],
                "cited_turn": 3,
            },
            {
                "name": "assigns_team",
                "held": False,
                "reason": "Assigned to billing instead of support.",
                "cited_turn": 5,
            },
            {
                "name": "offers_discount",
                "held": None,
                "verdict": "not_applicable",
                "reason": "Caller never requested a discount.",
            },
            {
                "name": "no_reason_passed",
                "held": True,
                "cited_turn": 0,
            },
            {
                "name": "bool_turn_ignored",
                "held": False,
                "cited_turn": True,
            },
            "plain_name",
        ]
    )

    assert entries[0]["verdict"] == SubGoalVerdict.PASSED
    assert entries[0]["reason"] == "Confirmed the Tuesday due date."
    assert entries[0]["evidence"] == ["transcript"]
    assert entries[0]["cited_turn"] == 3

    assert entries[1]["verdict"] == SubGoalVerdict.FAILED
    assert entries[1]["reason"] == "Assigned to billing instead of support."
    assert entries[1]["cited_turn"] == 5

    assert entries[2]["verdict"] == SubGoalVerdict.SKIPPED
    assert entries[2]["result"] == "not_applicable"
    assert entries[2]["reason"] == "Caller never requested a discount."

    assert entries[3]["verdict"] == SubGoalVerdict.PASSED
    assert "reason" not in entries[3]
    assert "cited_turn" not in entries[3]

    assert entries[4]["verdict"] == SubGoalVerdict.FAILED
    assert "reason" not in entries[4]
    assert "cited_turn" not in entries[4]

    assert entries[5]["verdict"] == SubGoalVerdict.SKIPPED
    assert "reason" not in entries[5]


def test_sub_goal_entries_truncate_long_reasons():
    long_reason = "x" * 700
    entries = sub_goal_entries(
        [
            {"name": "long_goal", "held": False, "reason": long_reason},
            {
                "name": "unscored_long",
                "held": None,
                "verdict": "inconclusive",
                "reason": long_reason,
            },
        ]
    )
    assert len(entries[0]["reason"]) == 500
    assert entries[0]["reason"] == "x" * 500
    assert len(entries[1]["reason"]) == 500
    assert entries[1]["reason"] == "x" * 500


def test_sub_goal_entries_mark_undecided_goals_pending_while_grading():
    from simulate.types import SubGoalVerdict

    entries = sub_goal_entries(
        [
            {"name": "already_passed", "held": True, "reason": "Verified."},
            {"name": "still_grading", "held": None},
            "authored_only",
        ],
        pending=True,
    )

    assert [entry["verdict"] for entry in entries] == [
        SubGoalVerdict.PASSED,
        SubGoalVerdict.PENDING,
        SubGoalVerdict.PENDING,
    ]
    assert entries[0]["reason"] == "Verified."
    assert "reason" not in entries[1]
    assert "reason" not in entries[2]


def test_eval_rows_include_subject_kind_and_worker_subject():
    call = SimpleNamespace(
        eval_outputs={
            "task-check": {
                "name": "read_only",
                "output": "Passed",
                "output_type": "Pass/Fail",
                "status": "completed",
                "source": "harness",
            },
            "worker-check": {
                "name": "read_only",
                "output": "Failed",
                "output_type": "Pass/Fail",
                "subject": "worker:order_lookup",
                "status": "completed",
                "source": "harness",
            },
        }
    )
    rows = {row["id"]: row for row in eval_rows(call, {})}
    assert rows["task-check"]["subject_kind"] == "task"
    assert "subject" not in rows["task-check"]
    assert "worker_id" not in rows["task-check"]
    assert rows["worker-check"]["subject_kind"] == "worker"
    assert rows["worker-check"]["subject"] == "worker:order_lookup"
    assert rows["worker-check"]["worker_id"] == "order_lookup"


def test_reader_failure_reason_uses_fixed_copy_for_voice_dispatch_unacknowledged():
    from simulate.services.run_results_v3 import (
        _FIXED_FAILURE_REASONS,
        _reader_failure_reason,
    )

    assert (
        _reader_failure_reason(
            {
                "failure": {
                    "code": "voice_dispatch_unacknowledged",
                    "message": "voice_dispatch_unacknowledged: agent never joined room",
                }
            }
        )
        == _FIXED_FAILURE_REASONS["voice_dispatch_unacknowledged"]
    )
    assert (
        _reader_failure_reason(
            {"failure": {"code": "unknown_engine_error", "message": "raw error"}}
        )
        is None
    )


@pytest.mark.django_db
def test_build_call_rows_sets_fixed_outcome_reason_for_voice_dispatch_unacknowledged(
    organization, workspace
):
    from simulate.models import RunTest, Scenarios, TestExecution
    from simulate.services.run_results_v3 import (
        _FIXED_FAILURE_REASONS,
        build_call_rows,
    )

    run_test = RunTest.no_workspace_objects.create(
        name="Voice dispatch run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="Voice dispatch scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    known = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        error_message="voice_dispatch_unacknowledged: dispatch timed out waiting for worker",
        call_metadata={
            "harness_scenario_key": "s1",
            "hosted_harness_receipt": {
                "failure": {
                    "code": "voice_dispatch_unacknowledged",
                    "message": "voice_dispatch_unacknowledged: dispatch timed out waiting for worker",
                }
            },
        },
    )
    unknown = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        error_message="something_else: agent raised runtime error",
        call_metadata={
            "harness_scenario_key": "s2",
            "hosted_harness_receipt": {
                "failure": {
                    "code": "something_else",
                    "message": "something_else: agent raised runtime error",
                }
            },
        },
    )

    rows, _columns = build_call_rows(execution)
    by_id = {str(row["id"]): row for row in rows}
    assert (
        by_id[str(known.id)]["outcome_reason"]
        == _FIXED_FAILURE_REASONS["voice_dispatch_unacknowledged"]
    )
    assert by_id[str(unknown.id)]["outcome_reason"] == "Agent raised runtime error"


@pytest.mark.parametrize(
    "diagnostic_name",
    [
        "field:bank_name",
        "entity:gstin",
        "diagnostic:asr_error_rate.v1",
        "  Diagnostic:no_hallucinated_occluded",
    ],
)
@pytest.mark.parametrize("harness_status", ["passed", None])
def test_optional_diagnostic_field_failure_does_not_overturn_passing_primary_verifier(
    diagnostic_name, harness_status
):
    """Diagnostic/advisory breakdowns (field:*, entity:*, diagnostic:*) must not fail a call when the primary verifier passed."""
    call = SimpleNamespace(
        call_metadata={"harness_outcome_status": harness_status}
        if harness_status
        else {},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "primary-score": {
                "kind": "metric",
                "name": "document_fields.v1_score",
                "output": 0.989796,
                "status": "completed",
                "source": "harness",
                "output_type": "score",
            },
            "primary-checkpoint": {
                "kind": "checkpoint",
                "name": "document_fields.v1",
                "output": "Passed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
            "diag-pass": {
                "kind": "checkpoint",
                "name": "field:invoice_number",
                "output": "Passed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
            "diag-fail": {
                "kind": "checkpoint",
                "name": diagnostic_name,
                "output": "Failed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
        },
    )
    assert call_outcome(call, {}) == "passed"


def test_primary_verifier_failure_and_diagnostic_only_and_configured_eval_failures_still_fail(
    settings,
):
    """Primary verifier failures, diagnostic-only calls, and configured/required eval failures still fail."""
    # Primary verifier failed -> failed
    primary_failed = SimpleNamespace(
        call_metadata={"harness_outcome_status": "failed"},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "primary": {
                "kind": "checkpoint",
                "name": "document_fields.v1",
                "output": "Failed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
            "diag": {
                "kind": "checkpoint",
                "name": "field:bank_name",
                "output": "Failed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
        },
    )
    assert call_outcome(primary_failed, {}) == "failed"

    # Diagnostic-only checks with no primary verifier and no harness outcome -> falls back to diagnostics
    diag_only_failed = SimpleNamespace(
        call_metadata={},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "diag-pass": {
                "kind": "checkpoint",
                "name": "field:invoice_number",
                "output": "Passed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
            "diag-fail": {
                "kind": "checkpoint",
                "name": "field:bank_name",
                "output": "Failed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
        },
    )
    assert call_outcome(diag_only_failed, {}) == "failed"

    # Harness passed with only diagnostic checks (no primary check in eval_outputs) -> passed
    harness_passed_diag_fail = SimpleNamespace(
        call_metadata={"harness_outcome_status": "passed"},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "diag-fail": {
                "kind": "checkpoint",
                "name": "field:bank_name",
                "output": "Failed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
        },
    )
    assert call_outcome(harness_passed_diag_fail, {}) == "passed"

    # Required configured eval still takes precedence and fails the call even if primary verifier passed
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    req_config = _config("pass_fail", required=True)
    req_failed_call = SimpleNamespace(
        call_metadata={"harness_outcome_status": "passed"},
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "req-1": {
                "status": "completed",
                "output_type": "Pass/Fail",
                "output": "Failed",
            },
            "primary": {
                "kind": "checkpoint",
                "name": "document_fields.v1",
                "output": "Passed",
                "status": "completed",
                "source": "harness",
                "output_type": "Pass/Fail",
            },
        },
    )
    assert call_outcome(req_failed_call, {"req-1": req_config}) == "failed"

    # Non-required configured eval (no required evals on run) preserves Chat/Voice behavior and fails
    opt_config = _config("pass_fail", required=False)
    assert call_outcome(req_failed_call, {"req-1": opt_config}) == "failed"
