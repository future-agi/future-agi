"""An evaluations-only rerun keeps the hosted harness's own results.

A call's ``eval_outputs`` holds the platform evals and, on a hosted harness run, the results the harness filed
(``source: harness``) from the run's receipt: its sub-goal verdicts, and results it filed under a result column's
config. The rerun clears only the platform's rows, and no platform writer puts a skipped, not-run, failed or
pending row over a harness result: only a sealed platform verdict replaces one.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
)
from simulate.models.test_execution import TestExecution as SimulationExecution
from simulate.services.call_rerun import kept_on_eval_rerun
from simulate.services.evaluation_denials import record_evaluation_denial
from simulate.services.test_executor import TestExecutor
from simulate.temporal.activities.xl import _run_evaluations_standalone
from simulate.utils.verdicts import (
    is_harness_result,
    pending_placeholder,
    store_eval_row,
    top_up_payer,
)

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
SKIPPED = {"name": "x", "status": "skipped", "skipped": True, "output": None}
FAILED = {"name": "x", "status": "Failed", "error": "error", "output": None}
PENDING = {"status": "pending"}


# --- the rule -----------------------------------------------------------------------------------------------


def test_only_the_harness_results_are_kept():
    outputs = {"h1": HARNESS, "h2": CHECKPOINT, "p1": PLATFORM, "odd": "not a dict"}

    assert kept_on_eval_rerun(outputs) == {"h1": HARNESS, "h2": CHECKPOINT}


@pytest.mark.parametrize("outputs", [None, {}, {"p1": PLATFORM}])
def test_a_call_with_no_harness_results_is_cleared_as_before(outputs):
    assert kept_on_eval_rerun(outputs) == {}


@pytest.mark.parametrize(
    "row", [SKIPPED, FAILED, PENDING], ids=["skipped", "failed", "pending"]
)
def test_a_harness_result_is_never_replaced_by_a_row_that_is_not_a_verdict(row):
    outputs = {"cfg": HARNESS}

    assert store_eval_row(outputs, "cfg", row) is False
    assert outputs == {"cfg": HARNESS}


def test_a_sealed_platform_verdict_replaces_a_harness_result():
    outputs = {"cfg": HARNESS}

    assert store_eval_row(outputs, "cfg", PLATFORM) is True
    assert outputs == {"cfg": PLATFORM}


@pytest.mark.parametrize(
    "existing", [None, PLATFORM, SKIPPED], ids=["empty", "platform", "skipped"]
)
def test_any_row_is_written_over_a_platform_row(existing):
    outputs = {} if existing is None else {"cfg": existing}

    assert store_eval_row(outputs, "cfg", SKIPPED) is True
    assert outputs == {"cfg": SKIPPED}


def test_a_regrade_placeholder_holds_a_harness_result_and_only_that():
    assert pending_placeholder(HARNESS) == {"status": "pending", "held": HARNESS}
    assert pending_placeholder(PLATFORM) == {"status": "pending"}
    assert pending_placeholder(None) == {"status": "pending"}


def test_a_top_up_placeholder_names_its_payer_until_another_row_replaces_it():
    """The eval task bills a top-up's payer from the row it grades, so the payer lasts
    exactly as long as that grading: any later placeholder or verdict drops it."""
    topped = pending_placeholder(HARNESS, bill_to="fix-2")

    assert topped == {"status": "pending", "held": HARNESS, "bill_to": "fix-2"}
    assert top_up_payer(topped) == "fix-2"
    assert top_up_payer(pending_placeholder(topped)) is None
    assert pending_placeholder(topped) == {"status": "pending", "held": HARNESS}
    assert top_up_payer({**PLATFORM, "bill_to": "fix-2"}) is None
    outputs = {"cfg": topped}
    assert store_eval_row(outputs, "cfg", PLATFORM) is True
    assert top_up_payer(outputs["cfg"]) is None


@pytest.mark.parametrize(
    "row", [SKIPPED, FAILED, PENDING], ids=["skipped", "failed", "pending"]
)
def test_a_held_harness_result_comes_back_when_the_regrade_ends_without_a_verdict(row):
    outputs = {"cfg": pending_placeholder(HARNESS)}

    assert store_eval_row(outputs, "cfg", row) is True
    assert outputs == {"cfg": HARNESS}


def test_a_regrade_verdict_replaces_the_held_harness_result():
    outputs = {"cfg": pending_placeholder(HARNESS)}

    assert store_eval_row(outputs, "cfg", PLATFORM) is True
    assert outputs == {"cfg": PLATFORM}


def test_a_placeholder_holding_a_platform_row_is_overwritten_as_before():
    outputs = {"cfg": {"status": "pending", "held": PLATFORM}}

    assert store_eval_row(outputs, "cfg", FAILED) is True
    assert outputs == {"cfg": FAILED}


def test_only_the_harness_marker_makes_a_harness_result():
    assert is_harness_result(HARNESS)
    assert not is_harness_result(PLATFORM)
    assert not is_harness_result({**HARNESS, "source": "platform"})
    assert not is_harness_result("harness")


# --- through the real rerun and the real writers ------------------------------------------------------------


def _call(organization, workspace, *, harness_column: bool = True):
    agent = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Rerun agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        languages=["en"],
    )
    run = RunTest.objects.create(
        organization=organization,
        workspace=workspace,
        name="Rerun",
        agent_definition=agent,
    )
    execution = SimulationExecution.objects.create(
        run_test=run, status=SimulationExecution.ExecutionStatus.COMPLETED
    )
    suite = Scenarios.objects.create(
        organization=organization,
        workspace=workspace,
        name="Suite",
        source="suite",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
    )
    template = EvalTemplate.objects.create(
        name="claim-x",
        organization=organization,
        workspace=workspace,
        config={"output": "Pass/Fail"},
    )
    # A harness result column: no mapping of its own, so only the harness fills it.
    column = SimulateEvalConfig.objects.create(
        name="Claim", eval_template=template, run_test=run, mapping={}
    )
    call = CallExecution.objects.create(
        scenario=suite,
        test_execution=execution,
        status=CallExecution.CallStatus.COMPLETED,
        eval_outputs={
            "h1": HARNESS,
            "h2": CHECKPOINT,
            "p1": PLATFORM,
            str(column.id): HARNESS,
        },
        call_metadata={"eval_completed": True},
    )
    return call, column


@pytest.fixture(autouse=True)
def _keep_the_test_connection():
    # The task and the runner drop stale connections first; in a test that would close the test's own.
    with (
        patch("simulate.temporal.activities.xl.close_old_connections"),
        patch("simulate.services.test_executor.close_old_connections"),
    ):
        yield


def _rerun_evals_only(auth_client, call):
    """An evaluations-only rerun of the one call through the chosen-calls route; returns the patched dispatch."""
    with patch(
        "simulate.temporal.client.rerun_call_executions",
        return_value={"workflow_id": "harness-rerun", "merged": False},
    ) as dispatch:
        response = auth_client.post(
            f"/simulate/test-executions/{call.test_execution_id}/rerun-calls/",
            {"rerun_type": "eval_only", "call_execution_ids": [str(call.id)]},
            format="json",
        )
    assert response.status_code == 200, response.content
    return dispatch


def _reloaded(call):
    return CallExecution.objects.select_related("test_execution__run_test").get(
        id=call.id
    )


@pytest.mark.integration
@pytest.mark.django_db
def test_an_evals_only_rerun_keeps_the_sub_goal_verdicts_and_reruns_the_platform_evals(
    auth_client, organization, workspace
):
    call, column = _call(organization, workspace)

    dispatch = _rerun_evals_only(auth_client, call)

    call.refresh_from_db()
    assert call.eval_outputs == {
        "h1": HARNESS,
        "h2": CHECKPOINT,
        str(column.id): HARNESS,
    }
    assert call.call_metadata["eval_completed"] is False
    dispatch.assert_called_once()
    assert dispatch.call_args.kwargs["call_execution_ids"] == [str(call.id)]
    assert dispatch.call_args.kwargs["eval_only"] is True


@pytest.mark.integration
@pytest.mark.django_db
def test_the_evaluation_task_keeps_a_harness_verdict_filed_under_its_result_column(
    auth_client, organization, workspace
):
    # The single-call path's task grades every live config of the run, the harness's result columns included.
    # With no transcript it marks the batch skipped; it must not mark the harness's own verdict skipped.
    call, column = _call(organization, workspace)
    _rerun_evals_only(auth_client, call)

    with patch(
        "simulate.services.test_executor.is_harness_run_test", return_value=True
    ):
        TestExecutor(initialize_voice_service=False)._run_simulate_evaluations(
            _reloaded(call)
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS
    assert call.eval_outputs["h1"] == HARNESS
    assert call.call_metadata["eval_completed"] is True


@pytest.mark.integration
@pytest.mark.django_db
def test_a_harness_column_the_platform_cannot_grade_keeps_the_harness_verdict(
    organization, workspace
):
    call, column = _call(organization, workspace)
    transcript = {
        "transcript": [{"role": "user", "content": "hi"}],
        "recording_url": None,
    }

    with (
        patch("simulate.services.test_executor.is_harness_run_test", return_value=True),
        patch.object(
            TestExecutor,
            "_get_conversation_presence_signals",
            return_value=(4, True, True),
        ),
        patch.object(
            TestExecutor, "_get_call_transcript_data", return_value=transcript
        ),
        patch.object(TestExecutor, "_run_single_simulate_evaluation") as graded,
    ):
        TestExecutor(initialize_voice_service=False)._run_simulate_evaluations(
            _reloaded(call)
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS
    graded.assert_not_called()


@pytest.mark.integration
@pytest.mark.django_db
def test_a_call_that_errored_keeps_the_harness_verdict(organization, workspace):
    call, column = _call(organization, workspace)

    with patch("simulate.services.scoring_status.call_errored", return_value=True):
        TestExecutor(initialize_voice_service=False)._run_simulate_evaluations(
            _reloaded(call)
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_the_standalone_runner_keeps_the_harness_verdict_without_a_transcript(
    organization, workspace
):
    call, column = _call(organization, workspace)

    _run_evaluations_standalone(_reloaded(call))

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS
    assert call.call_metadata["eval_completed"] is True


@pytest.mark.integration
@pytest.mark.django_db
def test_a_refused_regrade_keeps_the_harness_verdict(organization, workspace):
    call, column = _call(organization, workspace)

    record_evaluation_denial(
        call, column, SimpleNamespace(as_dict=lambda: {"code": "denied"})
    )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_a_regrade_that_fails_keeps_the_harness_verdict(organization, workspace):
    # The platform re-grades a harness result column it has inputs for; when that grade errors, the harness
    # verdict stays instead of an error row.
    call, column = _call(organization, workspace)

    with (
        patch(
            "simulate.services.test_executor.regrade_mapping",
            side_effect=RuntimeError("grader down"),
        ),
        pytest.raises(RuntimeError),
    ):
        TestExecutor(initialize_voice_service=False)._run_single_simulate_evaluation(
            column, _reloaded(call), {"transcript": []}, harness_run=True
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_a_standalone_regrade_that_fails_keeps_the_harness_verdict(
    organization, workspace
):
    from simulate.temporal.activities.xl import _run_single_evaluation

    call, column = _call(organization, workspace)

    with (
        patch(
            "simulate.temporal.activities.xl.effective_simulation_mapping",
            side_effect=RuntimeError("grader down"),
        ),
        pytest.raises(RuntimeError),
    ):
        _run_single_evaluation(column, _reloaded(call), {"transcript": []})

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_a_regrade_a_person_starts_puts_the_harness_verdict_back_when_its_grade_fails(
    organization, workspace
):
    from simulate.services.run_regrade import regrade_run_evals

    call, column = _call(organization, workspace)
    execution = call.test_execution

    with (
        patch(
            "simulate.services.run_regrade.regrade_mapping",
            return_value={"input": "transcript"},
        ),
        patch(
            "simulate.services.run_regrade.run_new_evals_on_call_executions_task"
        ) as task,
    ):
        regrade_run_evals(
            execution.run_test,
            [str(execution.id)],
            {str(execution.id): execution.status},
            [column.id],
            harness_run=True,
        )
    task.apply_async.assert_called_once()

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == {"status": "pending", "held": HARNESS}

    with (
        patch(
            "simulate.services.test_executor.regrade_mapping",
            side_effect=RuntimeError("grader down"),
        ),
        pytest.raises(RuntimeError),
    ):
        TestExecutor(initialize_voice_service=False)._run_single_simulate_evaluation(
            column, _reloaded(call), {"transcript": []}, harness_run=True
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_test_detail_refuses_editing_a_harness_owned_eval(
    organization, workspace, auth_client
):
    call, column = _call(organization, workspace)
    column.harness_managed = True
    column.save(update_fields=["harness_managed"])
    original_name = column.name
    url = (
        f"/simulate/run-tests/{call.test_execution.run_test.id}"
        f"/eval-configs/{column.id}/update/"
    )

    with patch("simulate.views.run_test.is_harness_run_test", return_value=True):
        response = auth_client.post(url, {"name": "Changed by user"}, format="json")

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "harness_result_column"
    assert b"is set by the harness and can't be edited here." in response.content
    column.refresh_from_db()
    assert column.name == original_name
    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_test_detail_refuses_rerunning_a_harness_owned_eval(
    organization, workspace, auth_client
):
    call, column = _call(organization, workspace)
    column.harness_managed = True
    column.save(update_fields=["harness_managed"])
    execution = call.test_execution
    url = (
        f"/simulate/run-tests/{execution.run_test.id}/eval-configs/{column.id}/update/"
    )

    with (
        patch("simulate.views.run_test.is_harness_run_test", return_value=True),
        patch("simulate.views.run_test.run_new_evals_on_call_executions_task") as task,
    ):
        response = auth_client.post(
            url,
            {"run": True, "test_execution_id": str(execution.id)},
            format="json",
        )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "harness_result_column"
    assert b"is set by the harness and can't be re-run here." in response.content
    task.apply_async.assert_not_called()
    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_test_detail_refuses_editing_and_rerunning_unflagged_uuid5_harness_eval(
    organization, workspace, auth_client
):
    from simulate.services.eval_config_edit import _HARNESS_EVAL_NAMESPACE

    call, column = _call(organization, workspace)
    execution = call.test_execution
    run_test = execution.run_test
    unflagged = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(
            _HARNESS_EVAL_NAMESPACE,
            f"{run_test.id}:{column.eval_template_id}:Harness Judge",
        ),
        name="Harness Judge",
        eval_template=column.eval_template,
        run_test=run_test,
        mapping={},
        harness_managed=False,
    )
    call.eval_outputs = {str(unflagged.id): dict(HARNESS)}
    call.save(update_fields=["eval_outputs"])
    url = f"/simulate/run-tests/{run_test.id}/eval-configs/{unflagged.id}/update/"

    with (
        patch("simulate.views.run_test.is_harness_run_test", return_value=True),
        patch("simulate.views.run_test.run_new_evals_on_call_executions_task") as task,
    ):
        edit_resp = auth_client.post(url, {"name": "Changed by user"}, format="json")
        rerun_resp = auth_client.post(
            url,
            {"run": True, "test_execution_id": str(execution.id)},
            format="json",
        )

    assert edit_resp.status_code == 409, edit_resp.content
    assert edit_resp.json()["code"] == "harness_result_column"
    assert rerun_resp.status_code == 409, rerun_resp.content
    assert rerun_resp.json()["code"] == "harness_result_column"
    task.apply_async.assert_not_called()
    unflagged.refresh_from_db()
    assert unflagged.name == "Harness Judge"
    call.refresh_from_db()
    assert call.eval_outputs[str(unflagged.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_test_detail_allows_editing_harness_eval_with_own_mapping_and_refuses_clearing(
    organization, workspace, auth_client
):
    call, column = _call(organization, workspace)
    column.mapping = {"output": "result"}
    column.save(update_fields=["mapping"])
    url = (
        f"/simulate/run-tests/{call.test_execution.run_test.id}"
        f"/eval-configs/{column.id}/update/"
    )

    with patch("simulate.views.run_test.is_harness_run_test", return_value=True):
        ok_resp = auth_client.post(url, {"name": "Updated by user"}, format="json")
        clear_resp = auth_client.post(url, {"mapping": {}}, format="json")

    assert ok_resp.status_code == 200, ok_resp.content
    assert clear_resp.status_code == 400, clear_resp.content
    assert b"needs at least one input mapped" in clear_resp.content
    column.refresh_from_db()
    assert column.name == "Updated by user"
    assert column.mapping == {"output": "result"}


@pytest.mark.integration
@pytest.mark.django_db
def test_test_detail_allows_editing_user_created_unmapped_eval_on_harness_run(
    organization, workspace, auth_client
):
    call, column = _call(organization, workspace)
    user_column = SimulateEvalConfig.objects.create(
        name="User Ask Eval",
        eval_template=column.eval_template,
        run_test=call.test_execution.run_test,
        mapping={},
    )
    url = (
        f"/simulate/run-tests/{call.test_execution.run_test.id}"
        f"/eval-configs/{user_column.id}/update/"
    )

    with patch("simulate.views.run_test.is_harness_run_test", return_value=True):
        response = auth_client.post(
            url,
            {"config": {"run_config": {"agent_mode": "deep"}}, "run": False},
            format="json",
        )

    assert response.status_code == 200, response.content
    user_column.refresh_from_db()
    assert user_column.config["run_config"]["agent_mode"] == "deep"


@pytest.mark.integration
@pytest.mark.django_db
def test_an_edit_and_rerun_puts_the_harness_verdict_back_when_its_grade_fails(
    organization, workspace, auth_client
):
    call, column = _call(organization, workspace)
    execution = call.test_execution

    with patch("simulate.views.run_test.run_new_evals_on_call_executions_task") as task:
        response = auth_client.post(
            f"/simulate/run-tests/{execution.run_test.id}/eval-configs/{column.id}/update/",
            {"run": True, "test_execution_id": str(execution.id)},
            format="json",
        )
    assert response.status_code == 200, response.content
    task.apply_async.assert_called_once()

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == {"status": "pending", "held": HARNESS}
    assert call.eval_outputs["h1"] == HARNESS

    with (
        patch(
            "simulate.services.test_executor.regrade_mapping",
            side_effect=RuntimeError("grader down"),
        ),
        pytest.raises(RuntimeError),
    ):
        TestExecutor(initialize_voice_service=False)._run_single_simulate_evaluation(
            column, _reloaded(call), {"transcript": []}, harness_run=True
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


def _held(call, column):
    call.eval_outputs = {
        **call.eval_outputs,
        str(column.id): pending_placeholder(HARNESS),
    }
    call.save(update_fields=["eval_outputs"])


@pytest.mark.integration
@pytest.mark.django_db
def test_a_regrade_whose_grader_never_started_puts_the_harness_verdict_back(
    organization, workspace
):
    call, column = _call(organization, workspace)
    _held(call, column)

    TestExecutor(initialize_voice_service=False)._settle_grading_that_never_ran(
        _reloaded(call),
        [str(column.id)],
        SimulateEvalConfig.objects.filter(id=column.id),
    )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_a_regrade_of_an_eval_removed_before_it_ran_puts_the_harness_verdict_back(
    organization, workspace
):
    call, column = _call(organization, workspace)
    _held(call, column)

    TestExecutor(initialize_voice_service=False)._drop_placeholders_of_removed_evals(
        _reloaded(call), [str(column.id)], SimulateEvalConfig.objects.none()
    )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_a_call_whose_processing_was_skipped_keeps_the_harness_verdict(
    organization, workspace
):
    from asgiref.sync import async_to_sync

    from simulate.temporal.activities.small import persist_processing_skip_state
    from simulate.temporal.types.activities import PersistProcessingSkipStateInput

    call, column = _call(organization, workspace)

    with patch("simulate.temporal.activities.small.close_old_connections"):
        async_to_sync(persist_processing_skip_state)(
            PersistProcessingSkipStateInput(
                call_id=str(call.id),
                processing_skipped=True,
                processing_skip_reason="No valid conversation",
                mark_eval_outputs_skipped=True,
            )
        )

    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == HARNESS
    assert call.eval_outputs["h1"] == HARNESS


@pytest.mark.integration
@pytest.mark.django_db
def test_queueing_a_finished_run_for_grading_holds_an_unsealed_harness_result(
    organization, workspace
):
    from simulate.services.harness_run_evals import queue_evals_for_finished_calls

    call, column = _call(organization, workspace)
    # A harness result the platform may grade again: the harness filed it as failed.
    failed_harness = {**HARNESS, "output": None, "status": "Failed"}
    call.eval_outputs = {**call.eval_outputs, str(column.id): failed_harness}
    call.save(update_fields=["eval_outputs"])

    # Dispatch waits for the outermost commit, which a test transaction never reaches.
    with patch(
        "simulate.services.harness_run_evals.regrade_mapping",
        return_value={"output": "transcript"},
    ):
        # A person's run-evals, which keeps the verdicts it replaces.
        counts = queue_evals_for_finished_calls(
            call.test_execution, [column], keep_replaced=True
        )

    assert counts[str(column.id)]["queued"] == 1
    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == {
        "status": "pending",
        "held": failed_harness,
    }

    # The regrade ends without a verdict of its own: the harness result comes back.
    assert store_eval_row(call.eval_outputs, str(column.id), FAILED) is True
    assert call.eval_outputs[str(column.id)] == failed_harness


def test_a_placeholder_written_over_a_held_placeholder_keeps_the_harness_result():
    assert pending_placeholder(pending_placeholder(HARNESS)) == {
        "status": "pending",
        "held": HARNESS,
    }
    assert pending_placeholder({"status": "pending", "held": PLATFORM}) == {
        "status": "pending"
    }


@pytest.mark.integration
@pytest.mark.django_db
def test_queueing_over_a_stuck_regrade_placeholder_keeps_the_harness_result(
    organization, workspace
):
    from simulate.services.harness_run_evals import queue_evals_for_finished_calls

    call, column = _call(organization, workspace)
    # A regrade's placeholder its job never closed; the call's eval side is closed, nothing queued recently.
    _held(call, column)

    with patch(
        "simulate.services.harness_run_evals.regrade_mapping",
        return_value={"output": "transcript"},
    ):
        # A person's run-evals, which keeps the verdicts it replaces.
        counts = queue_evals_for_finished_calls(
            call.test_execution, [column], keep_replaced=True
        )

    assert counts[str(column.id)]["queued"] == 1
    call.refresh_from_db()
    assert call.eval_outputs[str(column.id)] == {"status": "pending", "held": HARNESS}

    # The new grade fails too: the harness result comes back, not the failure.
    assert store_eval_row(call.eval_outputs, str(column.id), FAILED) is True
    assert call.eval_outputs[str(column.id)] == HARNESS
