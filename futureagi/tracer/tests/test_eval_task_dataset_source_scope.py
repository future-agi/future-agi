"""Workspace and project scoping tests for dataset-sourced EvalTask creation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.project import Project
from tracer.views.eval_task_dataset_source import EvalTaskDatasetSourceCreateView


def _make_project(organization, workspace, name, *, created_at=None):
    project = Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    if created_at is not None:
        Project.no_workspace_objects.filter(pk=project.pk).update(created_at=created_at)
        project.refresh_from_db()
    return project


def _make_eval_config(project, name):
    template, _ = EvalTemplate.no_workspace_objects.get_or_create(
        name=f"tpl-{project.id}",
        organization=project.organization,
        defaults={
            "description": "",
            "workspace": project.workspace,
            "output_type_normalized": "pass_fail",
            "config": {"output": "Pass/Fail"},
        },
    )
    return CustomEvalConfig.no_workspace_objects.create(
        project=project,
        eval_template=template,
        name=name,
        config={},
    )


def _post_dataset_source(user, organization, workspace, payload):
    factory = APIRequestFactory()
    django_req = factory.post(
        "/tracer/eval-task/dataset-source/",
        data=payload,
        format="json",
    )
    drf_req = Request(django_req, parsers=[JSONParser()])
    drf_req.user = user
    drf_req.organization = organization
    drf_req.workspace = workspace
    view = EvalTaskDatasetSourceCreateView()
    with patch(
        "tracer.views.eval_task_dataset_source.dataset_task_progress",
        return_value={"status": "pending", "total_rows": 0, "scored_rows": 0},
    ):
        return view.post(drf_req)


@pytest.mark.django_db
def test_default_workspace_member_cannot_target_other_workspace_project():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:6]}")
    ws_default = Workspace.objects.create(
        name="Default",
        organization=org,
        is_default=True,
    )
    ws_other = Workspace.objects.create(
        name="Other",
        organization=org,
        is_default=False,
    )
    member = User.objects.create(
        email=f"member-{uuid.uuid4().hex[:6]}@example.com",
        organization=org,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws_default,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="ds-default",
        organization=org,
        workspace=ws_default,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )
    project_b = _make_project(org, ws_other, f"proj-b-{uuid.uuid4().hex[:6]}")
    eval_b = _make_eval_config(project_b, "eval-b")

    resp = _post_dataset_source(
        member,
        org,
        ws_default,
        {
            "dataset_id": str(dataset.id),
            "project": str(project_b.id),
            "evals": [str(eval_b.id)],
            "name": "cross-ws-task",
            "run_immediately": False,
        },
    )

    assert resp.status_code == 400
    assert not EvalTask.no_workspace_objects.filter(project=project_b).exists()


@pytest.mark.django_db
def test_no_unscored_task_is_created_in_either_workspace():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:6]}")
    ws_default = Workspace.objects.create(
        name="Default",
        organization=org,
        is_default=True,
    )
    ws_other = Workspace.objects.create(
        name="Other",
        organization=org,
        is_default=False,
    )
    member = User.objects.create(
        email=f"member-{uuid.uuid4().hex[:6]}@example.com",
        organization=org,
        is_active=True,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="ds-fallback",
        organization=org,
        workspace=ws_default,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )
    older = datetime.now(UTC) - timedelta(days=2)
    newer = datetime.now(UTC) - timedelta(days=1)
    _make_project(org, ws_other, f"proj-b-{uuid.uuid4().hex[:6]}", created_at=older)
    _make_project(org, ws_default, f"proj-w0-{uuid.uuid4().hex[:6]}", created_at=newer)

    resp = _post_dataset_source(
        member,
        org,
        ws_default,
        {
            "dataset_id": str(dataset.id),
            "name": "fallback-task",
            "run_immediately": False,
        },
    )

    assert resp.status_code == 400
    assert "evaluation column" in str(resp.data)
    assert not EvalTask.no_workspace_objects.exists()


@pytest.mark.django_db
def test_cross_workspace_and_cross_project_evals_rejected():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:6]}")
    ws_a = Workspace.objects.create(name="WS-A", organization=org, is_default=False)
    ws_b = Workspace.objects.create(name="WS-B", organization=org, is_default=False)
    member = User.objects.create(
        email=f"member-{uuid.uuid4().hex[:6]}@example.com",
        organization=org,
        is_active=True,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="ds-a",
        organization=org,
        workspace=ws_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )
    project_a1 = _make_project(org, ws_a, f"proj-a1-{uuid.uuid4().hex[:6]}")
    project_a2 = _make_project(org, ws_a, f"proj-a2-{uuid.uuid4().hex[:6]}")
    project_b = _make_project(org, ws_b, f"proj-b-{uuid.uuid4().hex[:6]}")
    eval_a1 = _make_eval_config(project_a1, "eval-a1")
    eval_a2 = _make_eval_config(project_a2, "eval-a2")
    eval_b = _make_eval_config(project_b, "eval-b")

    resp_cross_ws = _post_dataset_source(
        member,
        org,
        ws_a,
        {
            "dataset_id": str(dataset.id),
            "project": str(project_a1.id),
            "evals": [str(eval_b.id)],
            "run_immediately": False,
        },
    )
    assert resp_cross_ws.status_code == 400

    resp_wrong_proj = _post_dataset_source(
        member,
        org,
        ws_a,
        {
            "dataset_id": str(dataset.id),
            "project": str(project_a1.id),
            "evals": [str(eval_a2.id)],
            "run_immediately": False,
        },
    )
    assert resp_wrong_proj.status_code == 400

    resp_mixed = _post_dataset_source(
        member,
        org,
        ws_a,
        {
            "dataset_id": str(dataset.id),
            "evals": [str(eval_a1.id), str(eval_a2.id)],
            "run_immediately": False,
        },
    )
    assert resp_mixed.status_code == 400
    assert not EvalTask.no_workspace_objects.filter(
        project__in=[project_a1, project_a2, project_b]
    ).exists()


@pytest.mark.django_db
def test_no_unscored_task_with_omitted_project_or_default_workspace():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:6]}")
    ws_default = Workspace.objects.create(
        name="Default",
        organization=org,
        is_default=True,
    )
    member = User.objects.create(
        email=f"member-{uuid.uuid4().hex[:6]}@example.com",
        organization=org,
        is_active=True,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="ds-ok",
        organization=org,
        workspace=ws_default,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )
    project_null = _make_project(org, None, f"proj-null-{uuid.uuid4().hex[:6]}")
    project_w0 = _make_project(org, ws_default, f"proj-w0-{uuid.uuid4().hex[:6]}")
    eval_w0 = _make_eval_config(project_w0, "eval-w0")

    resp_eval = _post_dataset_source(
        member,
        org,
        ws_default,
        {
            "dataset_id": str(dataset.id),
            "evals": [str(eval_w0.id)],
            "run_immediately": False,
        },
    )
    assert resp_eval.status_code == 400
    assert "evaluation column" in str(resp_eval.data)
    assert not EvalTask.no_workspace_objects.exists()

    resp_null = _post_dataset_source(
        member,
        org,
        ws_default,
        {
            "dataset_id": str(dataset.id),
            "project": str(project_null.id),
            "run_immediately": False,
        },
    )
    assert resp_null.status_code == 400
    assert "evaluation column" in str(resp_null.data)
    assert not EvalTask.no_workspace_objects.exists()


@pytest.mark.django_db
def test_refuse_unscored_dataset_task(user, organization, workspace, project):
    dataset = Dataset.no_workspace_objects.create(
        name="rows",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
    )
    response = _post_dataset_source(
        user,
        organization,
        workspace,
        {"dataset_id": str(dataset.pk), "project": str(project.pk)},
    )
    assert response.status_code == 400
    assert "evaluation column" in str(response.data)
    assert not EvalTask.no_workspace_objects.filter(project=project).exists()
