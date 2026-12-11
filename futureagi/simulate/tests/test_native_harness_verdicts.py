"""Keep native harness verdicts consistent across rows and database summaries."""

import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import CallExecution, Scenarios, SimulateEvalConfig, TestExecution
from simulate.models.run_test import RunTest
from simulate.services.run_results_v3 import call_outcome
from simulate.services.run_results_v3_page import run_calls_page
from simulate.services.run_results_v3_queries import (
    apply_run_call_query,
    run_calls_queryset,
)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "native,metadata,call_status,expected",
    [
        ({"output": False}, {}, "completed", "failed"),
        ({"output": " Failed "}, {}, "completed", "failed"),
        ({"output": " unsuccessful "}, {}, "completed", "failed"),
        ({"output": "SUCCESS"}, {}, "completed", "passed"),
        ({"output": "false"}, {}, "completed", "failed"),
        ({"output": "failure"}, {}, "completed", "failed"),
        ({"output": True, "status": " error "}, {}, "completed", "inconclusive"),
        ({"output": False, "status": "FAILED"}, {}, "completed", "inconclusive"),
        ({"output": False, "status": "pending"}, {}, "completed", "passed"),
        ({"output": False, "status": "skipped"}, {}, "completed", "passed"),
        ({"output": False, "source": "provider"}, {}, "completed", "passed"),
        ({"output": {"failure": True}}, {}, "completed", "passed"),
        (
            {"output": False},
            {"harness_outcome_status": "passed"},
            "completed",
            "failed",
        ),
        ({"output": False}, {}, "running", "inconclusive"),
        ({"output": False}, {}, "failed", "error"),
    ],
)
def test_native_check_rows_filters_and_counts_agree(
    organization, workspace, native, metadata, call_status, expected
):
    _assert_rows_filters_and_counts_agree(
        organization, workspace, native, metadata, call_status, expected
    )


@pytest.mark.django_db
def test_native_check_only_scores_when_required_evals_judge_the_call(
    settings, organization, workspace
):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    _assert_rows_filters_and_counts_agree(
        organization,
        workspace,
        {"output": False},
        {"harness_outcome_status": "passed"},
        "completed",
        "passed",
        required=True,
    )


@pytest.mark.django_db
def test_a_run_without_a_required_eval_keeps_its_grading_once_the_rule_is_on(
    settings, organization, workspace
):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    _assert_rows_filters_and_counts_agree(
        organization,
        workspace,
        {"output": False},
        {"harness_outcome_status": "passed"},
        "completed",
        "failed",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("required_status", "optional_status", "harness_status", "expected"),
    [
        ("skipped", "skipped", "passed", "inconclusive"),
        ("completed", "skipped", "passed", "passed"),
        ("pending", "skipped", "passed", "passed"),
        ("skipped", "completed", "failed", "failed"),
        ("skipped", "completed", None, "inconclusive"),
    ],
)
def test_skipped_required_eval_agrees_across_rows_filters_and_counts(
    settings,
    organization,
    workspace,
    required_status,
    optional_status,
    harness_status,
    expected,
):
    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
    run = RunTest.objects.create(
        name="Required skip parity", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run)
    scenario = Scenarios.objects.create(
        name="Required skip",
        source="Test",
        organization=organization,
        workspace=workspace,
    )
    template = EvalTemplate.objects.create(
        name="Conversation coherence",
        organization=organization,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )
    required_cfg = SimulateEvalConfig.objects.create(
        name="Conversation coherence",
        run_test=run,
        eval_template=template,
        config={"required": True},
    )
    optional_cfg = SimulateEvalConfig.objects.create(
        name="Optional tone",
        run_test=run,
        eval_template=template,
        config={"required": False},
    )
    metadata = (
        {"harness_outcome_status": harness_status} if harness_status is not None else {}
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        call_metadata=metadata,
        eval_outputs={
            str(required_cfg.id): {
                "status": required_status,
                "output": "Passed" if required_status == "completed" else None,
            },
            str(optional_cfg.id): {
                "status": optional_status,
                "output": "Passed" if optional_status == "completed" else None,
            },
        },
    )
    live_configs = {
        str(required_cfg.id): required_cfg,
        str(optional_cfg.id): optional_cfg,
    }
    queryset = run_calls_queryset(execution)
    assert call_outcome(call, live_configs) == expected
    assert queryset.get(pk=call.pk).result_outcome == expected
    for outcome in ("passed", "failed", "error", "inconclusive"):
        filtered = apply_run_call_query(queryset, {"filters": {"status": [outcome]}})
        assert filtered.count() == int(outcome == expected)
    summary = run_calls_page(
        execution, {"page": 1, "page_size": 1}, [], lambda: queryset
    )["summary"]
    assert summary["outcomes"][expected] == 1
    assert sum(summary["outcomes"].values()) == 1


def _assert_rows_filters_and_counts_agree(
    organization, workspace, native, metadata, call_status, expected, required=False
):
    run = RunTest.objects.create(
        name="Native checks", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run)
    scenario = Scenarios.objects.create(
        name="Native check",
        source="Test",
        organization=organization,
        workspace=workspace,
    )
    template = EvalTemplate.objects.create(
        name="Quality",
        organization=organization,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )
    config = SimulateEvalConfig.objects.create(
        name="Quality",
        run_test=run,
        eval_template=template,
        config={"required": True} if required else {},
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=call_status,
        call_metadata=metadata,
        eval_outputs={
            str(config.id): {"output": "Passed", "status": "completed"},
            "native-check": {"source": "harness", "status": "completed", **native},
        },
    )
    queryset = run_calls_queryset(execution)
    assert call_outcome(call, {str(config.id): config}) == expected
    assert queryset.get(pk=call.pk).result_outcome == expected
    for outcome in ("passed", "failed", "error", "inconclusive"):
        filtered = apply_run_call_query(queryset, {"filters": {"status": [outcome]}})
        assert filtered.count() == int(outcome == expected)
    summary = run_calls_page(
        execution, {"page": 1, "page_size": 1}, [], lambda: queryset
    )["summary"]
    assert summary["outcomes"][expected] == 1
    assert sum(summary["outcomes"].values()) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("deleted", [False, True])
def test_source_marked_configured_choices_are_not_judged_twice(
    organization, workspace, deleted
):
    run = RunTest.objects.create(
        name="Choices", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run)
    scenario = Scenarios.objects.create(
        name="Choice check",
        source="Test",
        organization=organization,
        workspace=workspace,
    )
    template = EvalTemplate.objects.create(
        name="Choice",
        organization=organization,
        output_type_normalized="deterministic",
        config={"output": "choices"},
        choice_scores={"false": 1.0},
    )
    config = SimulateEvalConfig.objects.create(
        name="Choice", run_test=run, eval_template=template, deleted=deleted
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        eval_outputs={
            str(config.id): {
                "source": "harness",
                "output": "false",
                "status": "completed",
            }
        },
    )
    live_configs = {} if deleted else {str(config.id): config}
    expected = "failed" if deleted else "passed"
    assert call_outcome(call, live_configs) == expected
    assert run_calls_queryset(execution).get(pk=call.pk).result_outcome == expected
