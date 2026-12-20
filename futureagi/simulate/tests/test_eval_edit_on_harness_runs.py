"""Editing and re-running eval configs on harness runs over HTTP.

``POST run-tests/{id}/eval-configs/{cfg}/update/`` refuses harness-managed
result columns with 409 ``harness_result_column`` so edits never overwrite
harness-owned columns or verdicts, while allowing user-owned unmapped Ask
evals to be edited without regression. Harness re-grades run through
``regrade_run_evals`` after pre-save readiness checks so refusals leave both
the config and call state untouched.
"""

from __future__ import annotations

import importlib
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.db import connection
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import HostedHarnessJob, SimulateEvalConfig, SimulateEvalResult
from simulate.models.test_execution import TestExecution
from simulate.services import run_regrade
from simulate.services.alk_simulate_ingestion import (
    _HARNESS_EVAL_NAMESPACE,
    _get_or_create_harness_eval_config,
)
from simulate.services.eval_config_edit import (
    HARNESS_RESULT_COLUMN,
    EvalConfigEditRefused,
    harness_column_refusal,
    is_harness_managed,
    keeps_own_mapping,
)
from simulate.services.harness_eval_suggestions import set_eval_requirement
from simulate.services.harness_evals import (
    _SELECTED_EVAL_NAMESPACE,
    regrade_mapping,
    runnable_eval_configs,
    selected_eval_configs,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.scoring_status import live_and_runnable_eval_names
from simulate.tests import test_scoring_status as scoring
from simulate.utils.verdicts import pending_placeholder

from .test_hosted_harness_channels import _payload

agent_definition = scoring.agent_definition
simulator_agent = scoring.simulator_agent
scenario = scoring.scenario
run_test = scoring.run_test
eval_template = scoring.eval_template

REFUSED_EDIT = "Task completion is set by the harness and can't be edited here."
HARNESS_VERDICT = {
    "status": "completed",
    "source": "harness",
    "output": "Failed",
    "name": "Task completion",
}


@pytest.fixture
def grading():
    """Spies on the re-grade task shared by ``run_regrade`` and ``UpdateEvalConfigView``."""
    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async"
    ) as apply_async:
        yield apply_async


@pytest.fixture
def harness_job(organization, workspace, run_test):
    """A hosted harness job linked to ``run_test``."""
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"eval-edit-on-harness-run-{uuid.uuid4()}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        run_test=run_test,
        state=HostedHarnessJob.State.COMPLETED,
    )
    job.refresh_from_db()
    return job


@pytest.fixture
def harness_run(harness_job):
    """A run test owned by a hosted harness environment."""
    return harness_job.run_test


@pytest.fixture
def suite_template(db):
    return EvalTemplate.objects.create(
        name="suite_edit_on_run_test",
        config={"required_keys": ["conversation"], "output": "Pass/Fail"},
        owner="system",
    )


@pytest.fixture
def user_template(db, organization, workspace):
    """A user-owned template: the platform cannot regrade it without an explicit mapping."""
    return EvalTemplate.objects.create(
        name="user_eval_on_run_test",
        config={"required_keys": ["conversation"], "output": "Pass/Fail"},
        organization=organization,
        workspace=workspace,
        owner="user",
    )


def _harness_column(run_test, template, *, name="Task completion", mapping=None):
    """A harness-managed result column created with the explicit ownership marker."""
    return SimulateEvalConfig.objects.create(
        name=name,
        eval_template=template,
        run_test=run_test,
        mapping={} if mapping is None else mapping,
        harness_managed=True,
    )


def _finished_run(run_test, config, *, metadata=None):
    """A completed run whose single call holds the harness verdict for ``config``."""
    execution = scoring._run(run_test, TestExecution.ExecutionStatus.COMPLETED)
    call = scoring._call(
        execution,
        metadata=metadata,
        eval_outputs={str(config.id): dict(HARNESS_VERDICT)},
    )
    return execution, call


def _update(client, run_test, config, body):
    return client.post(
        f"/simulate/run-tests/{run_test.id}/eval-configs/{config.id}/update/",
        body,
        format="json",
    )


def _edit_and_run(client, run_test, config, execution, body=None):
    return _update(
        client,
        run_test,
        config,
        {
            **(body or {"model": "x"}),
            "run": True,
            "test_execution_id": str(execution.id),
        },
    )


def _mapped_harness_cell(harness_run, eval_template, execution_status):
    """A mapped user eval on a harness run whose one call holds a harness verdict."""
    config = scoring._config(harness_run, eval_template, name="Politeness")
    execution = scoring._run(harness_run, execution_status)
    call = scoring._call(
        execution, eval_outputs={str(config.id): dict(HARNESS_VERDICT)}
    )
    return config, execution, call


def _row(config):
    """Every stored field an edit could change."""
    config.refresh_from_db()
    return {
        field: getattr(config, field)
        for field in (
            "name",
            "config",
            "mapping",
            "filters",
            "model",
            "error_localizer",
            "kb_id",
            "eval_template_id",
            "harness_managed",
            "updated_at",
        )
    }


def _call_state(call):
    call.refresh_from_db()
    return call.eval_outputs, call.call_metadata


def _kept_rows(call):
    return list(
        SimulateEvalResult.objects.filter(
            call_execution=call,
            origin=SimulateEvalResult.Origin.REPLACED_OWN_SCORE,
        ).order_by("question_key")
    )


def _filter():
    return {
        "column_id": "duration",
        "filter_config": {
            "filter_type": "number",
            "filter_op": "greater_than_or_equal",
            "filter_value": 10,
        },
    }


# --- Ownership helper and read-time belt ------------------------------------


def test_is_harness_managed_read_time_belt():
    """Unmodified harness UUID5 matches pre-backfill; renamed column does not."""
    run_test_id = uuid.uuid4()
    template_id = uuid.uuid4()
    harness_pk = uuid.uuid5(
        _HARNESS_EVAL_NAMESPACE, f"{run_test_id}:{template_id}:Task completion"
    )
    selected_pk = uuid.uuid5(_SELECTED_EVAL_NAMESPACE, f"{run_test_id}:{template_id}")

    unmodified = SimpleNamespace(
        id=harness_pk,
        run_test_id=run_test_id,
        eval_template_id=template_id,
        name="Task completion",
        harness_managed=False,
    )
    renamed = SimpleNamespace(
        id=harness_pk,
        run_test_id=run_test_id,
        eval_template_id=template_id,
        name="Renamed column",
        harness_managed=False,
    )
    persisted_renamed = SimpleNamespace(
        id=harness_pk,
        run_test_id=run_test_id,
        eval_template_id=template_id,
        name="Renamed column",
        harness_managed=True,
    )
    user_eval = SimpleNamespace(
        id=uuid.uuid4(),
        run_test_id=run_test_id,
        eval_template_id=template_id,
        name="Ask eval",
        harness_managed=False,
    )
    selected_eval = SimpleNamespace(
        id=selected_pk,
        run_test_id=run_test_id,
        eval_template_id=template_id,
        name="Selected eval",
        harness_managed=False,
    )

    assert is_harness_managed(unmodified) is True
    assert is_harness_managed(renamed) is False
    assert is_harness_managed(persisted_renamed) is True
    assert is_harness_managed(user_eval) is False
    assert is_harness_managed(selected_eval) is False


@pytest.mark.parametrize(
    ("harness_managed", "harness_run_flag", "bare_rerun", "name", "expected"),
    [
        pytest.param(
            True, True, False, "Task completion", REFUSED_EDIT, id="hosted-edit"
        ),
        pytest.param(
            True, False, False, "Task completion", REFUSED_EDIT, id="sdk-edit"
        ),
        pytest.param(
            True,
            True,
            False,
            None,
            "This evaluation is set by the harness and can't be edited here.",
            id="unnamed-edit",
        ),
        pytest.param(
            True,
            False,
            True,
            "Task completion",
            "Task completion is set by the harness and can't be re-run here.",
            id="sdk-bare-rerun",
        ),
        pytest.param(False, True, False, "Ask eval", None, id="user-hosted-edit"),
        pytest.param(False, False, False, "Ask eval", None, id="user-native-edit"),
    ],
)
def test_harness_column_refusal_unit(
    harness_managed, harness_run_flag, bare_rerun, name, expected
):
    config = SimpleNamespace(name=name, mapping={}, harness_managed=harness_managed)

    assert (
        harness_column_refusal(
            config, harness_run=harness_run_flag, bare_rerun=bare_rerun
        )
        == expected
    )


@pytest.mark.parametrize(
    "mapping",
    [
        pytest.param({}, id="empty"),
        pytest.param(None, id="null"),
        pytest.param(["transcript"], id="not-a-dict"),
    ],
)
def test_keeps_own_mapping(mapping):
    """The refusal names the eval as it was before the edit, not after."""
    check = keeps_own_mapping("Politeness")

    assert check(SimpleNamespace(name="Renamed", mapping={"text": "x"})) is None
    with pytest.raises(EvalConfigEditRefused) as refused:
        check(SimpleNamespace(name="Renamed", mapping=mapping))
    assert str(refused.value) == "Politeness needs at least one input mapped"


# --- Harness-managed column refusal (hosted, SDK, pre-backfill belt) --------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"name": "Renamed"}, id="rename"),
        pytest.param({"mapping": {"conversation": "transcript"}}, id="map-an-input"),
        pytest.param({"model": "x"}, id="model-only"),
    ],
)
@pytest.mark.parametrize("run", [True, False], ids=["run", "no-run"])
def test_a_harness_result_column_is_not_edited(
    auth_client, harness_run, suite_template, grading, body, run
):
    config = _harness_column(harness_run, suite_template)
    execution, call = _finished_run(harness_run, config)
    if run:
        body = {**body, "run": True, "test_execution_id": str(execution.id)}
    before = _row(config)
    cell = _call_state(call)

    response = _update(auth_client, harness_run, config, body)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == HARNESS_RESULT_COLUMN
    assert response.json()["detail"] == REFUSED_EDIT
    assert response.json()["result"] == REFUSED_EDIT
    assert _row(config) == before
    assert _call_state(call) == cell
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED
    grading.assert_not_called()


@pytest.mark.django_db
def test_a_harness_result_column_is_locked_on_an_sdk_run(
    auth_client, run_test, suite_template, grading
):
    """SDK/local-ALK harness columns are refused for both edits and bare reruns."""
    config = _harness_column(run_test, suite_template)
    execution, call = _finished_run(
        run_test,
        config,
        metadata={
            "harness_evaluations": [{"name": "Task completion", "passed": False}]
        },
    )
    before = _row(config)
    cell = _call_state(call)

    edit_response = _update(
        auth_client,
        run_test,
        config,
        {"model": "x", "run": True, "test_execution_id": str(execution.id)},
    )
    assert edit_response.status_code == 409, edit_response.content
    assert edit_response.json()["code"] == HARNESS_RESULT_COLUMN
    assert edit_response.json()["detail"] == REFUSED_EDIT
    assert _row(config) == before
    assert _call_state(call) == cell

    bare_response = _update(
        auth_client,
        run_test,
        config,
        {"run": True, "test_execution_id": str(execution.id)},
    )
    assert bare_response.status_code == 409, bare_response.content
    assert bare_response.json()["code"] == HARNESS_RESULT_COLUMN
    assert (
        bare_response.json()["detail"]
        == "Task completion is set by the harness and can't be re-run here."
    )
    assert 'Use "Re-run evals"' not in bare_response.json()["detail"]
    assert _call_state(call) == cell
    grading.assert_not_called()


@pytest.mark.django_db
def test_pre_backfill_uuid5_harness_column_is_locked_by_read_time_belt(
    auth_client, harness_run, suite_template, grading
):
    """Even before backfill flips ``harness_managed``, an unmodified UUID5 row is locked."""
    harness_pk = uuid.uuid5(
        _HARNESS_EVAL_NAMESPACE,
        f"{harness_run.id}:{suite_template.id}:Task completion",
    )
    config = SimulateEvalConfig.objects.create(
        id=harness_pk,
        name="Task completion",
        eval_template=suite_template,
        run_test=harness_run,
        mapping={},
        harness_managed=False,
    )
    before = _row(config)

    response = _update(auth_client, harness_run, config, {"name": "Renamed"})

    assert response.status_code == 409, response.content
    assert response.json()["code"] == HARNESS_RESULT_COLUMN
    assert _row(config) == before
    grading.assert_not_called()


# --- User-owned unmapped Ask evals on hosted harness runs -------------------


@pytest.mark.django_db
def test_unmapped_user_ask_eval_edit_and_run_rules_on_hosted_harness_run(
    auth_client, workspace, harness_run, user_template, grading
):
    """User-added unmapped Ask evals stay editable, refuse unmapped run=True before save, and run once mapped."""
    added = auth_client.post(
        f"/simulate/run-tests/{harness_run.id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": str(user_template.id),
                    "name": "Ask Eval",
                    "model": "gpt-4o-mini",
                    "config": {},
                }
            ]
        },
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert added.status_code == 201, added.content
    config = SimulateEvalConfig.objects.get(
        id=added.data["created_eval_configs"][0]["id"]
    )
    assert config.harness_managed is False
    assert config.mapping == {}

    execution = scoring._run(harness_run, TestExecution.ExecutionStatus.COMPLETED)
    call = scoring._call(execution)

    # 1. Edit without run -> 200 (editable!).
    edit_only = _update(
        auth_client,
        harness_run,
        config,
        {"model": "gpt-4o", "run": False},
    )
    assert edit_only.status_code == 200, edit_only.content
    config.refresh_from_db()
    assert config.model == "gpt-4o"
    assert config.mapping == {}
    grading.assert_not_called()

    # 2. Edit with run=True while still unmapped -> 400 BEFORE save!
    before = _row(config)
    unmapped_run = _update(
        auth_client,
        harness_run,
        config,
        {"model": "gpt-4.1", "run": True, "test_execution_id": str(execution.id)},
    )
    assert unmapped_run.status_code == 400, unmapped_run.content
    assert unmapped_run.json()["detail"] == "Ask Eval needs at least one input mapped"
    assert _row(config) == before
    grading.assert_not_called()

    # 3. Bare rerun while still unmapped -> 400 before dispatch.
    bare_unmapped = _update(
        auth_client,
        harness_run,
        config,
        {"run": True, "test_execution_id": str(execution.id)},
    )
    assert bare_unmapped.status_code == 400, bare_unmapped.content
    assert bare_unmapped.json()["detail"] == "Ask Eval needs at least one input mapped"
    grading.assert_not_called()

    # 4. Supply mapping + run=True -> 200 and dispatches grading.
    mapped_run = _update(
        auth_client,
        harness_run,
        config,
        {
            "mapping": {"conversation": "transcript"},
            "run": True,
            "test_execution_id": str(execution.id),
        },
    )
    assert mapped_run.status_code == 200, mapped_run.content
    config.refresh_from_db()
    assert config.mapping == {"conversation": "transcript"}
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.EVALUATING
    grading.assert_called_once_with(args=([str(call.id)], [str(config.id)]))


@pytest.mark.django_db
def test_unmapped_user_ask_eval_on_builtin_system_suite_template_remains_regradable(
    auth_client, harness_run, suite_template, grading
):
    """Unmapped user eval backed by a built-in system suite template uses ``regrade_mapping``."""
    config = SimulateEvalConfig.objects.create(
        name="Suite Ask",
        eval_template=suite_template,
        run_test=harness_run,
        mapping={},
        harness_managed=False,
    )
    assert regrade_mapping(config) == {"conversation": "transcript"}
    execution = scoring._run(harness_run, TestExecution.ExecutionStatus.COMPLETED)
    call = scoring._call(execution)

    response = _update(
        auth_client,
        harness_run,
        config,
        {"name": "Suite Ask v2", "run": True, "test_execution_id": str(execution.id)},
    )

    assert response.status_code == 200, response.content
    config.refresh_from_db()
    assert config.name == "Suite Ask v2"
    assert config.mapping == {}
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.EVALUATING
    grading.assert_called_once_with(args=([str(call.id)], [str(config.id)]))


@pytest.mark.django_db
def test_an_edit_that_drops_the_mapping_is_refused_on_a_harness_run(
    auth_client, harness_run, eval_template, grading
):
    config = scoring._config(harness_run, eval_template, name="Politeness")
    before = _row(config)

    response = _update(
        auth_client, harness_run, config, {"name": "Renamed", "mapping": {}}
    )

    assert response.status_code == 400, response.content
    assert response.json()["detail"] == "Politeness needs at least one input mapped"
    assert response.json()["result"] == "Politeness needs at least one input mapped"
    assert _row(config) == before
    grading.assert_not_called()


@pytest.mark.django_db
def test_a_run_no_harness_touched_edits_an_empty_mapping_config_as_before(
    auth_client, run_test, eval_template, grading
):
    config = scoring._config(run_test, eval_template, name="Politeness")

    response = _update(auth_client, run_test, config, {"mapping": {}})

    assert response.status_code == 200, response.content
    config.refresh_from_db()
    assert config.mapping == {}
    grading.assert_not_called()


# --- Harness regrade execution, concurrency, and failure handling -----------


@pytest.mark.django_db
def test_an_edit_and_run_keeps_harness_verdict_and_records_pre_edit_definition(
    auth_client, user, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )

    response = _edit_and_run(
        auth_client, harness_run, config, execution, {"name": "Politeness v2"}
    )

    assert response.status_code == 200, response.content
    assert (
        response.json()["message"]
        == "Evaluation config updated and rerun triggered successfully"
    )
    config.refresh_from_db()
    assert config.name == "Politeness v2"
    call.refresh_from_db()
    assert call.eval_outputs[str(config.id)] == pending_placeholder(HARNESS_VERDICT)
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.EVALUATING
    [kept] = _kept_rows(call)
    assert kept.question_key == str(config.id)
    assert kept.replaced_verdict == HARNESS_VERDICT
    assert kept.question_definition["name"] == "Politeness"
    assert kept.replaced_by_id == user.id
    grading.assert_called_once_with(args=([str(call.id)], [str(config.id)]))


@pytest.mark.django_db
def test_two_edit_and_run_requests_dispatch_once(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )

    first = _edit_and_run(auth_client, harness_run, config, execution)
    second = _edit_and_run(
        auth_client, harness_run, config, execution, {"model": "second"}
    )

    assert first.status_code == 200, first.content
    assert second.status_code == 409, second.content
    assert second.json()["code"] == "rerun_evals_run_not_completed"
    assert _row(config)["model"] == "x"
    grading.assert_called_once()
    call.refresh_from_db()
    assert call.eval_outputs[str(config.id)] == pending_placeholder(HARNESS_VERDICT)


@pytest.mark.django_db
def test_edit_and_run_losing_claim_keeps_edit_and_answers_200(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    real = regrade_mapping

    def other_request_claims_first(eval_config):
        TestExecution.objects.filter(id=execution.id).update(
            status=TestExecution.ExecutionStatus.EVALUATING
        )
        return real(eval_config)

    with patch(
        "simulate.services.run_regrade.regrade_mapping",
        side_effect=other_request_claims_first,
    ):
        response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 200, response.content
    assert response.json()["message"] == (
        "Evaluation config updated. Grading is already running on this run, so "
        "this change grades the next time evals run."
    )
    assert _row(config)["model"] == "x"
    grading.assert_not_called()
    assert _call_state(call)[0] == {str(config.id): HARNESS_VERDICT}


@pytest.mark.django_db
def test_bare_rerun_losing_claim_answers_409_already_running(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    real = regrade_mapping

    def other_request_claims_first(eval_config):
        TestExecution.objects.filter(id=execution.id).update(
            status=TestExecution.ExecutionStatus.EVALUATING
        )
        return real(eval_config)

    with patch(
        "simulate.services.run_regrade.regrade_mapping",
        side_effect=other_request_claims_first,
    ):
        response = _update(
            auth_client,
            harness_run,
            config,
            {"run": True, "test_execution_id": str(execution.id)},
        )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "rerun_evals_already_running"
    grading.assert_not_called()
    assert _call_state(call)[0] == {str(config.id): HARNESS_VERDICT}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "run_status",
    [
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
        TestExecution.ExecutionStatus.RUNNING,
    ],
)
def test_edit_and_run_on_non_completed_harness_run_returns_409_before_save(
    auth_client, harness_run, eval_template, grading, run_status
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, run_status
    )
    cell = _call_state(call)
    before = _row(config)

    response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "rerun_evals_run_not_completed"
    assert _row(config) == before
    assert _call_state(call) == cell
    execution.refresh_from_db()
    assert execution.status == run_status
    grading.assert_not_called()


@pytest.mark.django_db
def test_edit_and_run_on_running_non_harness_run_returns_409_before_save(
    auth_client, run_test, eval_template, grading
):
    config = scoring._config(run_test, eval_template, name="Politeness")
    execution = scoring._run(run_test, TestExecution.ExecutionStatus.RUNNING)
    call = scoring._call(execution)
    before = _row(config)
    cell = _call_state(call)

    response = _edit_and_run(auth_client, run_test, config, execution, {"name": "New"})

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "rerun_evals_run_not_completed"
    assert "COMPLETED, CANCELLED, or FAILED" in response.json()["result"]
    assert _row(config) == before
    assert _call_state(call) == cell
    grading.assert_not_called()


@pytest.mark.django_db
def test_edit_and_run_leaves_failed_calls_alone(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    failed_call = scoring._call(
        execution,
        status="failed",
        eval_outputs={str(config.id): dict(HARNESS_VERDICT)},
    )
    cell = _call_state(failed_call)

    response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 200, response.content
    assert _call_state(failed_call) == cell
    grading.assert_called_once_with(args=([str(call.id)], [str(config.id)]))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "job_state",
    [
        HostedHarnessJob.State.RUNNING,
        HostedHarnessJob.State.FINALIZING,
        HostedHarnessJob.State.CLEANING_UP,
        HostedHarnessJob.State.RETRY_WAIT,
    ],
)
def test_edit_and_run_on_still_finishing_harness_run_returns_409_before_save(
    auth_client, harness_run, eval_template, grading, job_state
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    HostedHarnessJob.no_workspace_objects.filter(run_test=harness_run).update(
        test_execution=execution, state=job_state
    )
    cell = _call_state(call)
    before = _row(config)

    response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "rerun_evals_still_finishing"
    assert _row(config) == before
    assert _call_state(call) == cell
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED
    grading.assert_not_called()


@pytest.mark.django_db
def test_edit_and_run_dispatch_failure_returns_200_and_puts_verdict_back(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    grading.side_effect = RuntimeError("broker down")

    response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 200, response.content
    assert "may not have started" in response.json()["message"]
    assert _row(config)["model"] == "x"
    assert _call_state(call)[0] == {str(config.id): HARNESS_VERDICT}
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.django_db
def test_bare_rerun_dispatch_failure_returns_500_and_puts_verdict_back(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    grading.side_effect = RuntimeError("broker down")

    response = _update(
        auth_client,
        harness_run,
        config,
        {"run": True, "test_execution_id": str(execution.id)},
    )

    assert response.status_code == 500, response.content
    assert response.json()["code"] == "rerun_evals_dispatch_failed"
    assert "may not have started" in response.json()["result"]
    assert _call_state(call)[0] == {str(config.id): HARNESS_VERDICT}
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.django_db
def test_bare_rerun_of_suite_harness_column_grades_and_keeps_verdict(
    auth_client, harness_run, suite_template, grading
):
    config = _harness_column(harness_run, suite_template)
    execution, call = _finished_run(harness_run, config)
    before = _row(config)

    response = _update(
        auth_client,
        harness_run,
        config,
        {"run": True, "test_execution_id": str(execution.id)},
    )

    assert response.status_code == 200, response.content
    assert response.json()["message"] == "Rerun triggered successfully"
    assert _row(config) == before
    call.refresh_from_db()
    assert call.eval_outputs[str(config.id)] == pending_placeholder(HARNESS_VERDICT)
    [kept] = _kept_rows(call)
    assert kept.replaced_verdict == HARNESS_VERDICT
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.EVALUATING
    grading.assert_called_once_with(args=([str(call.id)], [str(config.id)]))


@pytest.mark.django_db
def test_bare_rerun_of_non_regradable_harness_column_returns_409(
    auth_client, harness_run, user_template, grading
):
    config = _harness_column(harness_run, user_template)
    assert regrade_mapping(config) is None
    execution, call = _finished_run(harness_run, config)
    before = _row(config)
    cell = _call_state(call)

    response = _update(
        auth_client,
        harness_run,
        config,
        {"run": True, "test_execution_id": str(execution.id)},
    )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == HARNESS_RESULT_COLUMN
    assert 'Use "Re-run evals"' in response.json()["result"]
    assert response.json()["result"] == harness_column_refusal(
        config, harness_run=True, bare_rerun=True
    )
    assert _row(config) == before
    assert _call_state(call) == cell
    grading.assert_not_called()


@pytest.mark.django_db
def test_filters_only_edit_with_run_saves_filters_on_harness_run(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )

    response = _edit_and_run(
        auth_client, harness_run, config, execution, {"filters": [_filter()]}
    )

    assert response.status_code == 200, response.content
    assert _row(config)["filters"] == [_filter()]
    grading.assert_called_once_with(args=([str(call.id)], [str(config.id)]))


@pytest.mark.django_db
def test_edit_and_run_on_harness_run_with_no_completed_call_saves_nothing(
    auth_client, harness_run, eval_template, grading
):
    config = scoring._config(harness_run, eval_template, name="Politeness")
    execution = scoring._run(harness_run, TestExecution.ExecutionStatus.COMPLETED)
    scoring._call(execution, status="failed")
    before = _row(config)

    response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "rerun_evals_no_completed_call"
    assert response.json()["result"] == run_regrade.NO_COMPLETED_CALL_MESSAGE
    assert _row(config) == before
    grading.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("raised", "status_code", "code", "expected_message"),
    [
        (
            "RegradeEvalNotFound",
            409,
            "rerun_evals_changed",
            "This evaluation changed while the request was being made. Try again.",
        ),
        (
            "RegradeRefused",
            409,
            "rerun_evals_changed",
            "This evaluation changed while the request was being made. Try again.",
        ),
        (
            "RegradeNoCalls",
            400,
            "rerun_evals_no_completed_call",
            run_regrade.NO_COMPLETED_CALL_MESSAGE,
        ),
    ],
)
def test_post_save_regrade_refusal_mappings(
    auth_client,
    harness_run,
    eval_template,
    grading,
    raised,
    status_code,
    code,
    expected_message,
):
    config, execution, _ = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )

    with patch(
        "simulate.views.run_test.regrade_run_evals",
        side_effect=getattr(run_regrade, raised)(),
    ):
        response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == status_code, response.content
    assert response.json()["code"] == code
    assert response.json()["result"] == expected_message
    grading.assert_not_called()


@pytest.mark.django_db
def test_bare_rerun_on_soft_deleted_traces_environment_refuses_recording_eval(
    auth_client, harness_job, eval_template, grading
):
    """Deleting a traces-only HostedHarnessJob must not let a bare rerun dispatch a recording eval."""
    run_test = harness_job.run_test
    HostedHarnessJob.no_workspace_objects.filter(id=harness_job.id).update(
        artifact_level="traces",
        deleted=True,
        deleted_at=timezone.now(),
    )
    recording_eval = SimulateEvalConfig.objects.create(
        name="Audio quality",
        eval_template=eval_template,
        run_test=run_test,
        mapping={"output": "voice_recording"},
        harness_managed=False,
    )
    execution = scoring._run(run_test, TestExecution.ExecutionStatus.COMPLETED)
    scoring._call(execution)

    response = _update(
        auth_client,
        run_test,
        recording_eval,
        {"run": True, "test_execution_id": str(execution.id)},
    )

    assert response.status_code == 400, response.content
    assert "recording" in response.json()["detail"].lower()
    grading.assert_not_called()


@pytest.mark.django_db
def test_update_with_internal_verify_execution_returns_404(
    auth_client, organization, workspace, harness_job, eval_template, grading
):
    """Internal executions excluded by ``user_executions()`` answer 404, not 500."""
    run_test = harness_job.run_test
    config = scoring._config(run_test, eval_template, name="Politeness")
    internal_execution = scoring._run(run_test, TestExecution.ExecutionStatus.COMPLETED)
    scoring._call(internal_execution)

    verify_job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"verify-job-{uuid.uuid4()}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=verify_job.id).update(
        run_test=run_test,
        test_execution=internal_execution,
        verify_of=harness_job,
        state=HostedHarnessJob.State.COMPLETED,
    )
    before = _row(config)

    response = _edit_and_run(auth_client, run_test, config, internal_execution)

    assert response.status_code == 404, response.content
    assert _row(config) == before
    grading.assert_not_called()


# --- Runnability & requirement exclusions for harness-managed columns -------


@pytest.mark.django_db
def test_mapped_harness_managed_column_excluded_from_runnable_selected_and_requirements(
    harness_run, eval_template
):
    """Even if a harness-managed row carries a mapping, platform runnability and requirements ignore it."""
    harness_mapped = _harness_column(
        harness_run,
        eval_template,
        name="Harness mapped",
        mapping={"conversation": "transcript"},
    )
    user_mapped = scoring._config(harness_run, eval_template, name="User mapped")

    assert list(runnable_eval_configs(harness_run.id)) == [user_mapped]
    assert selected_eval_configs(harness_run, mapping_only=True) == [user_mapped]
    live, runnable = live_and_runnable_eval_names([harness_run.id])
    assert str(harness_mapped.id) in live[harness_run.id]
    assert str(harness_mapped.id) not in runnable[harness_run.id]
    assert str(user_mapped.id) in runnable[harness_run.id]
    assert set_eval_requirement(harness_run, harness_mapped.id, required=True) is None


# --- Ingestion self-heal and 0201 backfill migration ------------------------


@pytest.mark.django_db
def test_ingestion_sets_and_self_heals_harness_managed(run_test, suite_template):
    created = _get_or_create_harness_eval_config(
        run_test, suite_template, "Task completion"
    )
    assert created.harness_managed is True

    # Simulate an existing live row inserted before the new code rolled out.
    SimulateEvalConfig.all_objects.filter(id=created.id).update(harness_managed=False)
    healed_live = _get_or_create_harness_eval_config(
        run_test, suite_template, "Task completion"
    )
    assert healed_live.id == created.id
    assert healed_live.harness_managed is True

    # Simulate a soft-deleted row with harness_managed=False revived on re-ingestion.
    SimulateEvalConfig.all_objects.filter(id=created.id).update(
        deleted=True,
        deleted_at=timezone.now(),
        harness_managed=False,
    )
    revived = _get_or_create_harness_eval_config(
        run_test, suite_template, "Task completion"
    )
    assert revived.id == created.id
    assert revived.deleted is False
    assert revived.harness_managed is True


@pytest.mark.django_db
def test_backfill_migration_0201_classification_and_idempotency(
    harness_run,
    organization,
    workspace,
    agent_definition,
    simulator_agent,
    scenario,
    suite_template,
    user_template,
):
    """Backfill marks UUID5 and evidence-backed renamed harness rows while keeping unrelated UUID5 and Ask rows False."""
    from simulate.models import RunTest

    migration = importlib.import_module(
        "simulate.migrations.0201_backfill_simulateevalconfig_harness_managed"
    )

    sdk_run = RunTest.objects.create(
        name="SDK Run Test",
        description="SDK run with no HostedHarnessJob",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    sdk_run.scenarios.add(scenario)

    # 1. Primary O(1) UUID5 match on hosted run (even with 0 calls).
    primary_hosted = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(
            _HARNESS_EVAL_NAMESPACE,
            f"{harness_run.id}:{suite_template.id}:Primary Hosted",
        ),
        name="Primary Hosted",
        eval_template=suite_template,
        run_test=harness_run,
        mapping={},
        harness_managed=False,
    )

    # 2. Renamed hosted harness column (UUID5, mapped) backed by held.source == "harness".
    renamed_hosted = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(
            _HARNESS_EVAL_NAMESPACE,
            f"{harness_run.id}:{suite_template.id}:Original Hosted Name",
        ),
        name="Renamed Hosted",
        eval_template=suite_template,
        run_test=harness_run,
        mapping={"conversation": "transcript"},
        harness_managed=False,
    )

    # 3. Renamed SDK harness column (UUID5, no HostedHarnessJob) backed by source == "harness".
    renamed_sdk = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(
            _HARNESS_EVAL_NAMESPACE,
            f"{sdk_run.id}:{suite_template.id}:Original SDK Name",
        ),
        name="Renamed SDK",
        eval_template=suite_template,
        run_test=sdk_run,
        mapping={},
        harness_managed=False,
    )

    # 4. User eval with UUID5 under an unrelated namespace and NO harness output -> MUST stay False!
    unrelated_namespace = uuid.UUID("11111111-2222-3333-4444-555555555555")
    unrelated_uuid5_user = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(unrelated_namespace, f"{harness_run.id}:custom-user-eval"),
        name="Unrelated UUID5 User Eval",
        eval_template=user_template,
        run_test=harness_run,
        mapping={},
        harness_managed=False,
    )

    # 5. Selected eval under _SELECTED_EVAL_NAMESPACE -> stays False.
    selected_eval = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(_SELECTED_EVAL_NAMESPACE, f"{harness_run.id}:{user_template.id}"),
        name="Selected Eval",
        eval_template=user_template,
        run_test=harness_run,
        mapping={"conversation": "transcript"},
        harness_managed=False,
    )

    # 6. Person-added unmapped Ask eval (uuid4) on hosted run -> stays False.
    unmapped_ask = SimulateEvalConfig.objects.create(
        name="Person Ask Eval",
        eval_template=user_template,
        run_test=harness_run,
        mapping={},
        harness_managed=False,
    )

    # 7. Ordinary uuid4 unmapped row on a hosted run with a stored harness verdict -> flagged.
    unmapped_hosted_with_verdict = SimulateEvalConfig.objects.create(
        name="Legacy Unmapped Hosted Eval",
        eval_template=user_template,
        run_test=harness_run,
        mapping={},
        harness_managed=False,
    )

    hosted_exec = scoring._run(harness_run, TestExecution.ExecutionStatus.COMPLETED)
    scoring._call(
        hosted_exec,
        eval_outputs={
            str(renamed_hosted.id): pending_placeholder(HARNESS_VERDICT),
            str(unmapped_hosted_with_verdict.id): dict(HARNESS_VERDICT),
            str(unrelated_uuid5_user.id): {
                "status": "completed",
                "output": "Passed",
            },
        },
    )
    sdk_exec = scoring._run(sdk_run, TestExecution.ExecutionStatus.COMPLETED)
    scoring._call(
        sdk_exec,
        eval_outputs={str(renamed_sdk.id): dict(HARNESS_VERDICT)},
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration.backfill_harness_managed_eval_configs(django_apps, schema_editor)

    for cfg in (
        primary_hosted,
        renamed_hosted,
        renamed_sdk,
        unrelated_uuid5_user,
        selected_eval,
        unmapped_ask,
        unmapped_hosted_with_verdict,
    ):
        cfg.refresh_from_db()

    assert primary_hosted.harness_managed is True
    assert renamed_hosted.harness_managed is True
    assert renamed_sdk.harness_managed is True
    assert unrelated_uuid5_user.harness_managed is False
    assert selected_eval.harness_managed is False
    assert unmapped_ask.harness_managed is False
    assert unmapped_hosted_with_verdict.harness_managed is True

    # Running a second time is a no-op and preserves every classification.
    migration.backfill_harness_managed_eval_configs(django_apps, schema_editor)
    assert (
        SimulateEvalConfig.all_objects.filter(
            id__in=[
                primary_hosted.id,
                renamed_hosted.id,
                renamed_sdk.id,
                unrelated_uuid5_user.id,
                selected_eval.id,
                unmapped_ask.id,
                unmapped_hosted_with_verdict.id,
            ],
            harness_managed=True,
        ).count()
        == 4
    )


@pytest.mark.django_db
def test_backfill_migration_0201_skips_selected_eval_namespace_even_with_harness_output(
    harness_run,
    user_template,
):
    """A mapped row under _SELECTED_EVAL_NAMESPACE stays False even when harness output exists under its key."""
    migration = importlib.import_module(
        "simulate.migrations.0201_backfill_simulateevalconfig_harness_managed"
    )
    selected_eval = SimulateEvalConfig.objects.create(
        id=uuid.uuid5(_SELECTED_EVAL_NAMESPACE, f"{harness_run.id}:{user_template.id}"),
        name="Selected Eval With Harness Verdict",
        eval_template=user_template,
        run_test=harness_run,
        mapping={"conversation": "transcript"},
        harness_managed=False,
    )
    execution = scoring._run(harness_run, TestExecution.ExecutionStatus.COMPLETED)
    scoring._call(
        execution,
        eval_outputs={str(selected_eval.id): dict(HARNESS_VERDICT)},
    )

    migration.backfill_harness_managed_eval_configs(
        django_apps, SimpleNamespace(connection=connection)
    )
    selected_eval.refresh_from_db()
    assert selected_eval.harness_managed is False


@pytest.mark.django_db
def test_patch_run_test_refuses_moving_harness_managed_eval_config_to_another_run_test(
    auth_client,
    harness_run,
    organization,
    workspace,
    agent_definition,
    simulator_agent,
    scenario,
    suite_template,
    user_template,
):
    """PATCH /simulate/run-tests/{id}/ refuses re-attaching a harness-managed column to a different RunTest."""
    from simulate.models import RunTest

    other_run_test = RunTest.objects.create(
        name="Other Run Test",
        description="Target run test",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    other_run_test.scenarios.add(scenario)
    harness_cfg = SimulateEvalConfig.objects.create(
        name="Harness Judge",
        eval_template=suite_template,
        run_test=harness_run,
        mapping={},
        harness_managed=True,
    )
    user_cfg = SimulateEvalConfig.objects.create(
        name="User Eval",
        eval_template=user_template,
        run_test=harness_run,
        mapping={"conversation": "transcript"},
        harness_managed=False,
    )

    response = auth_client.patch(
        f"/simulate/run-tests/{other_run_test.id}/",
        {
            "name": "Should Not Save",
            "eval_config_ids": [str(user_cfg.id), str(harness_cfg.id)],
        },
        format="json",
    )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "harness_result_column"
    harness_cfg.refresh_from_db()
    user_cfg.refresh_from_db()
    other_run_test.refresh_from_db()
    assert harness_cfg.run_test_id == harness_run.id
    assert user_cfg.run_test_id == harness_run.id
    assert other_run_test.name == "Other Run Test"


def _run_limit_reached():
    from simulate.services.hosted_harness import HostedHarnessError

    return HostedHarnessError(
        "run_limit_reached",
        "This run reached its credit limit. Raise the limit to continue.",
        status_code=409,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("tool_eval", [False, True])
def test_edit_and_run_at_run_credit_limit_returns_409_before_save(
    auth_client, harness_run, eval_template, grading, tool_eval
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    harness_run.enable_tool_evaluation = tool_eval
    harness_run.save(update_fields=["enable_tool_evaluation"])
    cell = _call_state(call)
    before = _row(config)

    with patch(
        "simulate.services.run_regrade.assert_run_credit_budget_available",
        side_effect=_run_limit_reached(),
    ) as budget_check:
        response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "run_limit_reached"
    assert response.json()["result"] == (
        "This run reached its credit limit. Raise the limit to continue."
    )
    # Asked before the save with the units the re-grade would queue: one per
    # completed call, plus the tool-call eval when the run test grades it.
    budget_check.assert_called_once()
    assert budget_check.call_args.kwargs["queued_eval_units"] == (
        2 if tool_eval else 1
    )
    assert budget_check.call_args.kwargs["organization_id"] == (
        harness_run.organization_id
    )
    assert _row(config) == before
    assert _call_state(call) == cell
    execution.refresh_from_db()
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED
    grading.assert_not_called()


@pytest.mark.django_db
def test_bare_rerun_at_run_credit_limit_returns_409_and_queues_nothing(
    auth_client, harness_run, eval_template, grading
):
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    cell = _call_state(call)

    with patch(
        "simulate.services.run_regrade.assert_run_credit_budget_available",
        side_effect=_run_limit_reached(),
    ):
        response = _update(
            auth_client,
            harness_run,
            config,
            {"run": True, "test_execution_id": str(execution.id)},
        )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "run_limit_reached"
    assert _call_state(call) == cell
    grading.assert_not_called()


@pytest.mark.django_db
def test_edit_and_run_credit_limit_hit_after_save_answers_200_not_500(
    auth_client, harness_run, eval_template, grading
):
    """Headroom can move between the preflight and the re-grade. The edit is
    already saved then, so the answer says it was saved and grading did not
    start, instead of a 500 that hides a saved change."""
    config, execution, call = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )
    cell = _call_state(call)

    with patch(
        "simulate.views.run_test.regrade_run_evals",
        side_effect=_run_limit_reached(),
    ):
        response = _edit_and_run(auth_client, harness_run, config, execution)

    assert response.status_code == 200, response.content
    assert response.json()["message"] == (
        "Evaluation config updated. Grading did not start: This run reached "
        "its credit limit. Raise the limit to continue."
    )
    assert _row(config)["model"] == "x"
    assert _call_state(call) == cell
    grading.assert_not_called()


@pytest.mark.django_db
def test_bare_rerun_credit_limit_hit_in_regrade_returns_409(
    auth_client, harness_run, eval_template, grading
):
    config, execution, _ = _mapped_harness_cell(
        harness_run, eval_template, TestExecution.ExecutionStatus.COMPLETED
    )

    with patch(
        "simulate.views.run_test.regrade_run_evals",
        side_effect=_run_limit_reached(),
    ):
        response = _update(
            auth_client,
            harness_run,
            config,
            {"run": True, "test_execution_id": str(execution.id)},
        )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "run_limit_reached"
    grading.assert_not_called()
