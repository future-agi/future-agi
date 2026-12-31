"""Tests for tool-only re-grade (A4) and content-hash 'Test repaired since this
run' drift detection + re-grade idempotency (A6)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    RunTest,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services.harness_eval_suggestions import set_eval_requirement
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
    eval_config_grading_hash,
)
from simulate.services.test_executor import (
    TestExecutor,
    run_new_evals_on_call_executions_task,
)
from simulate.tests import test_harness_environment_evals as env_evals

environment = env_evals.environment


@pytest.fixture
def env_client(auth_client):
    return auth_client


finished_run = env_evals.finished_run
ENVIRONMENTS = env_evals.ENVIRONMENTS


def _regrade(client, job_id, execution_id, workspace, body):
    return client.post(
        f"{ENVIRONMENTS}/{job_id}/runs/{execution_id}/evaluations/run/",
        body,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _calls_v3(client, execution_id, workspace):
    return client.get(
        f"/simulate/v3/test-executions/{execution_id}/calls/",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _mapped_eval(
    job,
    name="Politeness",
    template_name="politeness_a6",
    *,
    eval_type="llm",
    config=None,
):
    template = EvalTemplate.objects.create(
        name=template_name,
        eval_type=eval_type,
        config={"required_keys": ["output"], "output": "Pass/Fail"},
        criteria="Agent is polite and helpful.",
        organization=job.organization,
    )
    return SimulateEvalConfig.objects.create(
        name=name,
        eval_template=template,
        run_test=job.run_test,
        config=config if config is not None else {"criteria": "Initial rubric"},
        mapping={"output": "transcript"},
    )


def _harness_only_eval(job, name="Sub-goal check"):
    template = EvalTemplate.objects.create(
        name=f"subgoal_{uuid.uuid4().hex[:8]}",
        config={"required_keys": ["conversation"], "output": "Pass/Fail"},
        owner="user",
        organization=job.organization,
    )
    return SimulateEvalConfig.objects.create(
        name=name,
        eval_template=template,
        run_test=job.run_test,
        config={"criteria": "Initial harness check"},
        mapping={},
    )


def _stamp_snapshot(execution, run_test):
    meta = dict(execution.execution_metadata or {})
    meta[GRADING_SNAPSHOT_KEY] = build_grading_snapshot(run_test)
    execution.execution_metadata = meta
    execution.save(update_fields=["execution_metadata"])


@pytest.mark.django_db
def test_tool_only_regrade_http_accepts_empty_eval_ids_when_tool_eval_enabled(
    env_client, environment, finished_run, workspace
):
    environment.run_test.agent_definition.agent_type = (
        AgentDefinition.AgentTypeChoices.TEXT
    )
    environment.run_test.agent_definition.save(update_fields=["agent_type"])
    call = env_evals._call(finished_run, metadata=env_evals._graded())
    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async"
    ) as dispatch:
        response = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [], "enable_tool_evaluation": True},
        )

    assert response.status_code == 202, response.content
    assert response.json() == {"call_execution_count": 1}
    dispatch.assert_called_once_with(args=([str(call.id)], []))
    finished_run.refresh_from_db()
    assert finished_run.status == TestExecution.ExecutionStatus.EVALUATING
    assert (
        RunTest.objects.get(id=environment.run_test_id).enable_tool_evaluation is True
    )


@pytest.mark.django_db
def test_tool_only_regrade_http_refuses_versionless_voice_env_with_409(
    env_client, environment, finished_run, workspace
):
    env_evals._call(finished_run, metadata=env_evals._graded())
    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async"
    ) as dispatch:
        response = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [], "enable_tool_evaluation": True},
        )

    assert response.status_code == 409, response.content
    assert (
        response.json()["detail"]
        == "Tool-call evaluation is not available for a voice environment yet"
    )
    dispatch.assert_not_called()
    assert (
        RunTest.objects.get(id=environment.run_test_id).enable_tool_evaluation is False
    )


@pytest.mark.django_db
def test_tool_only_regrade_503_restores_enable_tool_evaluation_and_snapshot(
    env_client, environment, finished_run, workspace
):
    environment.run_test.agent_definition.agent_type = (
        AgentDefinition.AgentTypeChoices.TEXT
    )
    environment.run_test.agent_definition.save(update_fields=["agent_type"])
    env_evals._call(finished_run, metadata=env_evals._graded())
    _stamp_snapshot(finished_run, environment.run_test)

    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async",
        side_effect=TimeoutError("broker down"),
    ):
        response = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [], "enable_tool_evaluation": True},
        )

    assert response.status_code == 503, response.content
    assert (
        RunTest.objects.get(id=environment.run_test_id).enable_tool_evaluation is False
    )
    finished_run.refresh_from_db()
    assert finished_run.status == TestExecution.ExecutionStatus.COMPLETED
    assert (
        finished_run.execution_metadata[GRADING_SNAPSHOT_KEY]["enable_tool_evaluation"]
        is False
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        {"eval_config_ids": []},
        {"eval_config_ids": [], "enable_tool_evaluation": False},
    ],
)
def test_empty_eval_ids_without_tool_eval_true_is_still_refused(
    env_client, environment, finished_run, workspace, body
):
    response = _regrade(env_client, environment.id, finished_run.id, workspace, body)

    assert response.status_code == 400, response.content
    assert response.json()["details"] == {
        "eval_config_ids": ["This list may not be empty."]
    }


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
def test_run_new_evals_task_dispatches_tool_only_regrade_and_completes_run(
    environment, finished_run
):
    """Regression test for test_executor.py:6421 — eval_config_ids=[] with
    enable_tool_evaluation=True must dispatch _run_simulate_evaluations_task
    instead of settling as never-run."""
    call = env_evals._call(
        finished_run,
        metadata={
            "eval_started": True,
            "eval_completed": False,
            "csat_completed": True,
        },
    )
    environment.run_test.enable_tool_evaluation = True
    environment.run_test.save(update_fields=["enable_tool_evaluation"])
    TestExecution.objects.filter(id=finished_run.id).update(
        status=TestExecution.ExecutionStatus.EVALUATING
    )

    with patch(
        "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
    ) as child_dispatch:
        child_dispatch.return_value.id = "task-tool-1"
        result = run_new_evals_on_call_executions_task._original_func(
            [str(call.id)], []
        )

    assert result["total_call_executions"] == 1
    child_dispatch.assert_called_once_with(
        args=(str(call.id),),
        kwargs={"eval_config_ids": [], "skip_existing": False},
    )

    # End-to-end execution of _run_simulate_evaluations reaches _run_tool_evaluation
    # and transitions the run back from EVALUATING to COMPLETED.
    executor = TestExecutor(initialize_voice_service=False)
    with patch.object(executor, "_run_tool_evaluation") as run_tool:
        executor._run_simulate_evaluations(
            call, eval_config_ids=[], skip_existing=False
        )

    run_tool.assert_called_once()
    call.refresh_from_db()
    finished_run.refresh_from_db()
    assert call.call_metadata["eval_completed"] is True
    assert finished_run.status == TestExecution.ExecutionStatus.COMPLETED


@pytest.mark.django_db
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
def test_run_new_evals_task_settles_when_tool_eval_disabled_or_configs_deleted(
    environment, finished_run
):
    call = env_evals._call(
        finished_run,
        metadata={"eval_started": True, "eval_completed": False},
    )
    environment.run_test.enable_tool_evaluation = False
    environment.run_test.save(update_fields=["enable_tool_evaluation"])

    with (
        patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
        ) as child_dispatch,
        patch(
            "simulate.services.test_executor._settle_grading_that_never_ran"
        ) as settle,
    ):
        empty_result = run_new_evals_on_call_executions_task._original_func(
            [str(call.id)], []
        )
        deleted_result = run_new_evals_on_call_executions_task._original_func(
            [str(call.id)], [str(uuid.uuid4())]
        )

    assert empty_result["total_call_executions"] == 0
    assert deleted_result["total_call_executions"] == 0
    child_dispatch.assert_not_called()
    assert settle.call_count == 2


@pytest.mark.django_db
def test_a6_rename_and_required_toggle_do_not_trigger_regrade_banner(
    env_client, environment, finished_run, workspace
):
    cfg = _mapped_eval(environment)
    env_evals._call(finished_run, metadata=env_evals._graded())
    _stamp_snapshot(finished_run, environment.run_test)
    hash_before = eval_config_grading_hash(cfg)

    # Rename bumps updated_at but must NOT change hash or trigger banner.
    cfg.name = "Politeness renamed"
    cfg.save(update_fields=["name", "updated_at"])
    assert eval_config_grading_hash(cfg) == hash_before

    resp_after_rename = _calls_v3(env_client, finished_run.id, workspace)
    assert resp_after_rename.status_code == 200
    assert resp_after_rename.json()["execution"]["regrade_available"] is None

    # Toggling required applies live without re-grading and must NOT trigger banner.
    set_eval_requirement(environment.run_test, cfg.id, required=True)
    cfg.refresh_from_db()
    assert eval_config_grading_hash(cfg) == hash_before

    resp_after_req = _calls_v3(env_client, finished_run.id, workspace)
    assert resp_after_req.status_code == 200
    assert resp_after_req.json()["execution"]["regrade_available"] is None


@pytest.mark.django_db
def test_a6_rubric_edit_and_tool_flip_trigger_regrade_banner_with_credits(
    env_client, environment, finished_run, workspace, dollar_credit_client
):
    cfg = _mapped_eval(environment, name="Policy Check", eval_type="llm")
    env_evals._call(finished_run, metadata=env_evals._graded())
    _stamp_snapshot(finished_run, environment.run_test)

    # Edit rubric/config -> must trigger regrade_available.
    cfg.config = {"criteria": "Stricter policy rubric"}
    cfg.save(update_fields=["config", "updated_at"])

    with patch(
        "simulate.services.harness_usage.is_cloud_billing_active", return_value=True
    ):
        resp = _calls_v3(env_client, finished_run.id, workspace)

    assert resp.status_code == 200
    regrade_info = resp.json()["execution"]["regrade_available"]
    assert regrade_info == {
        "changed_evals": [{"id": str(cfg.id), "name": "Policy Check"}],
        "tool_evaluation_added": False,
        "regrade_call_count": 1,
        "scenario_count": 1,
        # In the $1 credits the run's own cost is shown in.
        "estimated_credits": 0.02,
    }

    # Flip enable_tool_evaluation ON too -> banner includes both.
    environment.run_test.enable_tool_evaluation = True
    environment.run_test.save(update_fields=["enable_tool_evaluation"])

    with patch(
        "simulate.services.harness_usage.is_cloud_billing_active", return_value=True
    ):
        both_resp = _calls_v3(env_client, finished_run.id, workspace)

    both = both_resp.json()["execution"]["regrade_available"]
    assert both["changed_evals"] == [{"id": str(cfg.id), "name": "Policy Check"}]
    assert both["tool_evaluation_added"] is True
    assert both["estimated_credits"] == 0.04

    # OSS omits credit estimate cleanly.
    with patch(
        "simulate.services.harness_usage.is_cloud_billing_active", return_value=False
    ):
        oss_resp = _calls_v3(env_client, finished_run.id, workspace)
    assert (
        oss_resp.json()["execution"]["regrade_available"]["estimated_credits"] is None
    )


@pytest.mark.django_db
def test_a6_harness_only_subgoal_never_triggers_regrade_banner(
    env_client, environment, finished_run, workspace
):
    harness_cfg = _harness_only_eval(environment, name="Harness sub-goal")
    env_evals._call(finished_run, metadata=env_evals._graded())
    # Even if a snapshot somehow carried the harness-only eval id with a stale
    # hash, strict regrade_mapping(c) is not None gating suppresses it.
    finished_run.execution_metadata = {
        **(finished_run.execution_metadata or {}),
        GRADING_SNAPSHOT_KEY: {
            "eval_hashes": {str(harness_cfg.id): "stale-hash"},
            "enable_tool_evaluation": False,
        },
    }
    finished_run.save(update_fields=["execution_metadata"])

    harness_cfg.config = {"criteria": "Edited sub-goal"}
    harness_cfg.save(update_fields=["config", "updated_at"])

    resp = _calls_v3(env_client, finished_run.id, workspace)
    assert resp.status_code == 200
    assert resp.json()["execution"]["regrade_available"] is None


@pytest.mark.django_db
def test_a6_regrade_clears_banner_restores_on_503_and_returns_409_while_running(
    env_client, environment, finished_run, workspace
):
    cfg = _mapped_eval(environment, name="Refund Accuracy")
    env_evals._call(finished_run, metadata=env_evals._graded())
    _stamp_snapshot(finished_run, environment.run_test)

    cfg.config = {"criteria": "Updated rubric"}
    cfg.save(update_fields=["config", "updated_at"])

    # 1. Dispatch failure (503) must restore grading_snapshot so banner stays visible.
    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async",
        side_effect=TimeoutError("broker down"),
    ):
        failed = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [str(cfg.id)]},
        )
    assert failed.status_code == 503
    after_503 = _calls_v3(env_client, finished_run.id, workspace)
    assert after_503.json()["execution"]["regrade_available"] is not None

    # 2. Successful re-grade updates snapshot and moves run to EVALUATING.
    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async"
    ) as dispatch:
        accepted = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [str(cfg.id)]},
        )
        assert accepted.status_code == 202
        dispatch.assert_called_once()

        # 3. Second concurrent request while EVALUATING returns 409 conflict.
        conflict = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [str(cfg.id)]},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"] == "Only a finished run can be graded again"

    # 4. Once grading completes, snapshot matches so banner stays cleared.
    TestExecution.objects.filter(id=finished_run.id).update(
        status=TestExecution.ExecutionStatus.COMPLETED
    )
    after_complete = _calls_v3(env_client, finished_run.id, workspace)
    assert after_complete.status_code == 200
    assert after_complete.json()["execution"]["regrade_available"] is None


@pytest.mark.django_db
def test_a6_tool_eval_snapshot_is_monotonic_across_off_and_on_toggle(
    env_client, environment, finished_run, workspace
):
    cfg = _mapped_eval(environment, name="Policy Check")
    environment.run_test.enable_tool_evaluation = True
    environment.run_test.save(update_fields=["enable_tool_evaluation"])
    env_evals._call(finished_run, metadata=env_evals._graded())
    _stamp_snapshot(finished_run, environment.run_test)

    # Toggle tool eval OFF, edit and re-grade another eval, then toggle tool eval back ON.
    environment.run_test.enable_tool_evaluation = False
    environment.run_test.save(update_fields=["enable_tool_evaluation"])
    cfg.config = {"criteria": "Tighter check"}
    cfg.save(update_fields=["config", "updated_at"])

    with patch(
        "simulate.services.test_executor.run_new_evals_on_call_executions_task.apply_async"
    ):
        resp = _regrade(
            env_client,
            environment.id,
            finished_run.id,
            workspace,
            {"eval_config_ids": [str(cfg.id)]},
        )
    assert resp.status_code == 202
    TestExecution.objects.filter(id=finished_run.id).update(
        status=TestExecution.ExecutionStatus.COMPLETED
    )

    environment.run_test.enable_tool_evaluation = True
    environment.run_test.save(update_fields=["enable_tool_evaluation"])

    after = _calls_v3(env_client, finished_run.id, workspace)
    assert after.status_code == 200
    assert after.json()["execution"]["regrade_available"] is None
