"""An evaluations-only rerun keeps the hosted harness's own results.

A call's ``eval_outputs`` holds the platform evals and, on a hosted harness run, the harness's sub-goal
verdicts (``source: harness``) ingested from the run's receipt. The evals-only rerun cleared the whole
column and re-ran only the platform evals, so every sub-goal verdict on the run was lost for good.
"""

from unittest.mock import patch

import pytest

from simulate.models import AgentDefinition, CallExecution, RunTest, Scenarios
from simulate.models.test_execution import TestExecution as SimulationExecution
from simulate.views.run_test import _rerun_call_executions, kept_on_eval_rerun

HARNESS = {
    "name": "refund_outcome_communicated",
    "output": "Passed",
    "output_type": "Pass/Fail",
    "status": "completed",
    "source": "harness",
    "kind": "judge",
}
CHECKPOINT = {**HARNESS, "name": "order_inspected", "kind": "checkpoint"}
PLATFORM = {"name": "conversation_coherence", "output": 1.0, "status": "completed"}


def test_only_the_harness_results_are_kept():
    outputs = {"h1": HARNESS, "h2": CHECKPOINT, "p1": PLATFORM, "odd": "not a dict"}

    assert kept_on_eval_rerun(outputs) == {"h1": HARNESS, "h2": CHECKPOINT}


def test_a_harness_result_filed_under_a_config_the_rerun_regrades_is_not_kept():
    # A platform eval the harness graded for the run sits under that config's id. The rerun grades the config
    # again, so keeping the old result would read as already done to its completion check.
    outputs = {"cfg-1": HARNESS, "h2": CHECKPOINT, "p1": PLATFORM}

    assert kept_on_eval_rerun(outputs, ["cfg-1", "p1"]) == {"h2": CHECKPOINT}


@pytest.mark.parametrize("outputs", [None, {}, {"p1": PLATFORM}])
def test_a_call_with_no_harness_results_is_cleared_as_before(outputs):
    assert kept_on_eval_rerun(outputs) == {}


@pytest.mark.integration
@pytest.mark.django_db
def test_an_evals_only_rerun_keeps_the_sub_goal_verdicts_and_reruns_the_platform_evals(organization, workspace):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Rerun agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
    )
    run = RunTest.objects.create(organization=organization, workspace=workspace, name="Rerun", agent_definition=agent)
    execution = SimulationExecution.objects.create(run_test=run, status=SimulationExecution.ExecutionStatus.COMPLETED)
    suite = Scenarios.objects.create(
        organization=organization,
        workspace=workspace,
        name="Suite",
        source="suite",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
    )
    call = CallExecution.objects.create(
        scenario=suite,
        test_execution=execution,
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={"h1": HARNESS, "h2": CHECKPOINT, "p1": PLATFORM},
        call_metadata={"eval_completed": True},
    )

    with patch("simulate.views.run_test._run_simulate_evaluations_task") as task:
        ok, failed, _calls, pending_evals = _rerun_call_executions([call], "eval_only")

    call.refresh_from_db()
    assert (ok, failed, pending_evals) == ([str(call.id)], [], True)
    assert call.eval_outputs == {"h1": HARNESS, "h2": CHECKPOINT}
    assert call.call_metadata["eval_completed"] is False
    task.apply_async.assert_called_once_with(args=(str(call.id),))
