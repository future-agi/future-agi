"""API and locking tests for eval-task run conditions and webhooks."""

from unittest.mock import patch

import pytest
from django.db.models.query import QuerySet
from rest_framework import status

import model_hub.tasks  # noqa: F401
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.project import Project
from tracer.serializers.eval_task import EvalTaskSerializer
from tracer.serializers.eval_task_conditions import (
    lock_task_graph,
    validate_run_condition,
)

CREATE_URL = "/tracer/eval-task/"
UPDATE_URL = "/tracer/eval-task/update_eval_task/"
DETAILS_URL = "/tracer/eval-task/get_eval_details/"


def _make_template(*, organization, workspace, name):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        description="",
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
    )


def _make_config(*, project, template, name):
    return CustomEvalConfig.no_workspace_objects.create(
        name=name,
        project=project,
        eval_template=template,
        model="gpt-4o-mini",
        config={},
        mapping={},
        filters={},
    )


def _make_task(*, project, name, run_type=RunType.CONTINUOUS, **extra):
    return EvalTask.no_workspace_objects.create(
        name=name,
        project=project,
        filters={"project_id": str(project.id)},
        sampling_rate=100.0,
        spans_limit=None if run_type == RunType.CONTINUOUS else 100,
        run_type=run_type,
        status=EvalTaskStatus.PAUSED,
        row_type=RowType.SPANS,
        **extra,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_update_eval_task_and_details_round_trip_conditions_and_webhook(
    auth_client, organization, workspace, project, monkeypatch
):
    """update_eval_task writes and clears run_condition and webhook fields."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync", lambda *a, **kw: None
    )
    tpl = _make_template(
        organization=organization, workspace=workspace, name="Cond Webhook Tpl"
    )
    cfg = _make_config(project=project, template=tpl, name="Cond Webhook Eval")
    upstream = _make_task(project=project, name="Upstream Task")
    upstream.evals.add(cfg)
    downstream = _make_task(project=project, name="Downstream Task")
    downstream.evals.add(cfg)

    run_cond = {
        "task_id": str(upstream.id),
        "eval_config_id": str(cfg.id),
        "operator": "fail",
        "value": None,
    }
    wh_cond = {
        "eval_config_id": str(cfg.id),
        "operator": "fail",
        "value": None,
    }

    resp = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(downstream.id),
            "edit_type": "edit_rerun",
            "run_condition": run_cond,
            "webhook_url": "https://hooks.example.com/eval",
            "webhook_condition": wh_cond,
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK

    details = auth_client.get(DETAILS_URL, {"eval_id": str(downstream.id)})
    assert details.status_code == status.HTTP_200_OK
    result = details.json()["result"]
    assert result["run_condition"] == run_cond
    assert result["webhook_configured"] is True
    assert result["webhook_condition"] == wh_cond
    assert "webhook_url" not in result

    downstream.status = EvalTaskStatus.PAUSED
    downstream.save(update_fields=["status"])
    clear_resp = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(downstream.id),
            "edit_type": "edit_rerun",
            "run_condition": None,
            "webhook_url": "",
            "webhook_condition": None,
        },
        format="json",
    )
    assert clear_resp.status_code == status.HTTP_200_OK

    cleared = auth_client.get(DETAILS_URL, {"eval_id": str(downstream.id)}).json()[
        "result"
    ]
    assert cleared["run_condition"] is None
    assert cleared["webhook_configured"] is False
    assert cleared["webhook_condition"] is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_create_reuse_existing_skips_tasks_with_run_condition_or_webhook(
    auth_client, organization, workspace, project, monkeypatch
):
    """reuse_existing never merges plain tasks with conditional or webhook tasks."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync", lambda *a, **kw: None
    )
    tpl = _make_template(
        organization=organization, workspace=workspace, name="Reuse Tpl"
    )
    cfg = _make_config(project=project, template=tpl, name="Reuse Eval")
    upstream = _make_task(project=project, name="Reuse Upstream")
    upstream.evals.add(cfg)

    base_payload = {
        "project": str(project.id),
        "name": "Webhook Task",
        "run_type": RunType.CONTINUOUS,
        "row_type": RowType.SPANS,
        "sampling_rate": 100.0,
        "evals": [str(cfg.id)],
        "filters": {},
        "reuse_existing": True,
    }
    first = auth_client.post(
        CREATE_URL,
        {
            **base_payload,
            "webhook_url": "https://hooks.example.com/reuse",
            "webhook_condition": {
                "eval_config_id": str(cfg.id),
                "operator": "fail",
            },
        },
        format="json",
    )
    assert first.status_code == status.HTTP_200_OK
    first_id = first.json()["result"]["id"]

    plain = auth_client.post(
        CREATE_URL,
        {**base_payload, "name": "Plain Task"},
        format="json",
    )
    assert plain.status_code == status.HTTP_200_OK
    plain_id = plain.json()["result"]["id"]
    assert plain_id != first_id

    conditional = auth_client.post(
        CREATE_URL,
        {
            **base_payload,
            "name": "Conditional Task",
            "run_condition": {
                "task_id": str(upstream.id),
                "eval_config_id": str(cfg.id),
                "operator": "fail",
            },
        },
        format="json",
    )
    assert conditional.status_code == status.HTTP_200_OK
    cond_id = conditional.json()["result"]["id"]
    assert cond_id not in (first_id, plain_id)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_detail_patch_project_move_rejects_when_dependent_task_exists(
    auth_client, organization, workspace, project
):
    """Moving an upstream task to another project fails if a dependent relies on it."""
    other_project = Project.no_workspace_objects.create(
        name="Other Move Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    tpl = _make_template(
        organization=organization, workspace=workspace, name="Move Tpl"
    )
    cfg = _make_config(project=project, template=tpl, name="Move Eval")
    other_cfg = _make_config(
        project=other_project, template=tpl, name="Other Move Eval"
    )
    upstream = _make_task(project=project, name="Move Upstream")
    upstream.evals.add(cfg)
    downstream = _make_task(
        project=project,
        name="Move Downstream",
        run_condition={
            "task_id": str(upstream.id),
            "eval_config_id": str(cfg.id),
            "operator": "fail",
            "value": None,
        },
    )
    downstream.evals.add(cfg)

    resp = auth_client.patch(
        f"/tracer/eval-task/{upstream.id}/",
        {"project": str(other_project.id), "evals": [str(other_cfg.id)]},
        format="json",
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.django_db
def test_lock_task_graph_uses_no_key_update_and_preserves_hidden_evals(
    organization, workspace, project
):
    """lock_task_graph locks Project with no_key=True and hidden evals stay valid."""
    tpl = _make_template(
        organization=organization, workspace=workspace, name="Lock Tpl"
    )
    hidden_cfg = _make_config(project=project, template=tpl, name="Hidden Eval")
    visible_cfg = _make_config(project=project, template=tpl, name="Visible Eval")
    task = _make_task(
        project=project,
        name="Hidden Eval Task",
        webhook_url="https://hooks.example.com/hidden",
        webhook_condition={
            "eval_config_id": str(hidden_cfg.id),
            "operator": "fail",
            "value": None,
        },
    )
    task.evals.add(hidden_cfg, visible_cfg)

    calls = []
    orig_sfu = QuerySet.select_for_update

    def _record_sfu(self_qs, *args, **kwargs):
        calls.append(kwargs)
        return orig_sfu(self_qs, *args, **kwargs)

    with patch.object(
        QuerySet, "select_for_update", autospec=True, side_effect=_record_sfu
    ):
        with lock_task_graph(instance=task):
            validate_run_condition({"evals": [visible_cfg, hidden_cfg]}, instance=task)

    assert any(kw.get("no_key") is True for kw in calls)

    serializer = EvalTaskSerializer(
        task,
        data={"name": "Updated Name"},
        partial=True,
        context={"preserved_eval_ids": {hidden_cfg.id}},
    )
    assert serializer.is_valid(), serializer.errors
