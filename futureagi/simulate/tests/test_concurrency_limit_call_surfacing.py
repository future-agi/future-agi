"""Concurrency-limit call failures persist a clear reason and surface in v3 run results."""

from __future__ import annotations

import pytest
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.run_test import RunTest
from simulate.temporal.activities.small import _persist_processing_skip_state_locked
from simulate.temporal.types.activities import PersistProcessingSkipStateInput
from simulate.utils.processing_outcomes import (
    CONCURRENCY_LIMIT_REASON,
    is_concurrency_limit_failure,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("concurrency-limit-exceeded", True),
        ("over-concurrency-limit", True),
        ("Over Concurrency Limit", True),
        ("Rate limit exceeded.", True),
        ("Too many concurrent calls for this account", True),
        ("You have reached your maximum concurrency limit", True),
        ("customer-ended-call", False),
        ("assistant-ended-call", False),
        ("RuntimeError: internal detail", False),
        ("", False),
        (None, False),
    ],
)
def test_is_concurrency_limit_failure(value, expected):
    assert is_concurrency_limit_failure(value) is expected


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestConcurrencyLimitCallSurfacing:
    def _setup_execution(self, organization, workspace):
        run_test = RunTest.no_workspace_objects.create(
            name="Concurrency surfacing run",
            organization=organization,
            workspace=workspace,
        )
        execution = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
        )
        scenario = Scenarios.objects.create(
            name="Concurrency scenario",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.SCRIPT,
            organization=organization,
            workspace=workspace,
        )
        template = EvalTemplate.objects.create(
            name="Concurrency eval",
            organization=organization,
            output_type_normalized="percentage",
            pass_threshold=0.5,
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="Concurrency eval",
            run_test=run_test,
            eval_template=template,
        )
        return execution, scenario, eval_config

    def test_v3_calls_surfaces_concurrency_limit_outcome_and_reason(
        self, auth_client, organization, workspace
    ):
        execution, scenario, _eval_config = self._setup_execution(
            organization, workspace
        )
        failed_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            ended_reason="concurrency-limit-exceeded",
            error_message=None,
            eval_outputs={},
        )
        dead_completed_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            ended_reason="over-concurrency-limit",
            error_message="",
            eval_outputs={},
        )
        unrelated_failed_call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            ended_reason="assistant-ended-call",
            error_message=None,
            eval_outputs={},
        )

        response = auth_client.get(
            f"/simulate/v3/test-executions/{execution.id}/calls/"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        rows = {item["id"]: item for item in response.json()["results"]}

        assert rows[str(failed_call.id)]["outcome"] == "error"
        assert rows[str(failed_call.id)]["outcome_reason"] == CONCURRENCY_LIMIT_REASON

        assert rows[str(dead_completed_call.id)]["outcome"] == "error"
        assert (
            rows[str(dead_completed_call.id)]["outcome_reason"]
            == CONCURRENCY_LIMIT_REASON
        )

        assert rows[str(unrelated_failed_call.id)]["outcome"] == "error"
        assert rows[str(unrelated_failed_call.id)]["outcome_reason"] is None

    def test_persist_processing_skip_state_preserves_concurrency_limit_reason(
        self, organization, workspace
    ):
        execution, scenario, eval_config = self._setup_execution(
            organization, workspace
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            ended_reason="Over Concurrency Limit",
            error_message=None,
            eval_outputs={},
        )

        updated = _persist_processing_skip_state_locked(
            PersistProcessingSkipStateInput(
                call_id=str(call.id),
                processing_skipped=True,
                processing_skip_reason=(
                    "Call has no conversation messages, so processing was skipped."
                ),
                mark_eval_outputs_skipped=True,
            ),
            child_rerun_id=None,
        )
        assert updated is True

        call.refresh_from_db()
        assert call.error_message == CONCURRENCY_LIMIT_REASON
        assert call.call_metadata["processing_skipped"] is True
        assert call.call_metadata["processing_skip_reason"] == CONCURRENCY_LIMIT_REASON
        assert (
            call.eval_outputs[str(eval_config.id)]["reason"] == CONCURRENCY_LIMIT_REASON
        )

    def test_python_sql_and_scan_outcomes_agree_for_concurrency_limit_call(
        self, organization, workspace
    ):
        from simulate.services.run_results_v3 import call_outcome
        from simulate.services.run_results_v3_queries import run_calls_queryset
        from simulate.services.run_results_v3_scan import _outcome, scan_call_values

        execution, scenario, _eval_config = self._setup_execution(
            organization, workspace
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            ended_reason="over-concurrency-limit",
            error_message="",
            eval_outputs={},
        )

        py_outcome = call_outcome(call, {})
        sql_outcome = (
            run_calls_queryset(execution)
            .filter(id=call.id)
            .values_list("result_outcome", flat=True)
            .get()
        )
        scan_rows = {
            row["id"]: row["result_outcome"]
            for row in scan_call_values(execution, columns=[])
        }
        direct_scan_outcome = _outcome(
            status=call.status,
            harness_status=None,
            failed=False,
            errored=False,
            passed=False,
            concurrency_limit_error=is_concurrency_limit_failure(
                call.ended_reason, call.error_message
            ),
        )

        assert py_outcome == "error"
        assert sql_outcome == "error"
        assert scan_rows[str(call.id)] == "error"
        assert direct_scan_outcome == "error"
