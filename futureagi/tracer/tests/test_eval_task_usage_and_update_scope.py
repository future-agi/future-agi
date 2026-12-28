"""Workspace scoping for eval-task usage summaries and configuration updates."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

# Break the import cycle (see test_eval_logger_schema.py for the
# canonical comment).
import model_hub.tasks  # noqa: F401
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.project import Project

USAGE_URL = "/tracer/eval-task/get_usage/"
UPDATE_URL = "/tracer/eval-task/update_eval_task/"


def _make_template(*, organization, workspace, name, output_type="pass_fail"):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        description="",
        organization=organization,
        workspace=workspace,
        output_type_normalized=output_type,
        config={"output": "Pass/Fail"},
    )


def _make_config(*, project, template, name, model="gpt-4o-mini"):
    return CustomEvalConfig.no_workspace_objects.create(
        name=name,
        project=project,
        eval_template=template,
        model=model,
        config={},
        mapping={},
        filters={},
    )


def _make_outside_configs(project, user):
    """Create live evaluators in another workspace and in another organization."""
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Scope Workspace",
        organization=project.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_ws_project = Project.no_workspace_objects.create(
        name="Other Scope Workspace Project",
        organization=project.organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_ws_template = _make_template(
        organization=project.organization,
        workspace=other_workspace,
        name="Other Workspace Secret Template",
    )
    other_ws_config = _make_config(
        project=other_ws_project,
        template=other_ws_template,
        name="Secret Other Workspace Eval",
        model="secret-other-ws-model",
    )

    other_org = Organization.objects.create(name="Other Scope Org")
    other_org_workspace = Workspace.no_workspace_objects.create(
        name="Other Scope Org Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_org_project = Project.no_workspace_objects.create(
        name="Other Scope Org Project",
        organization=other_org,
        workspace=other_org_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    other_org_template = _make_template(
        organization=other_org,
        workspace=other_org_workspace,
        name="Other Org Secret Template",
    )
    other_org_config = _make_config(
        project=other_org_project,
        template=other_org_template,
        name="Secret Other Org Eval",
        model="secret-other-org-model",
    )
    return other_ws_config, other_org_config


def _make_task(*, project, run_type=RunType.HISTORICAL, name="Scoped Eval Task"):
    return EvalTask.objects.create(
        project=project,
        name=name,
        filters={},
        sampling_rate=100.0,
        spans_limit=100,
        run_type=run_type,
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.SPANS,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_get_usage_summary_scopes_linked_evaluators_to_caller_workspace(
    auth_client, organization, workspace, project, user
):
    """Usage summary eval metadata returns only active evaluators in scope."""
    visible_template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Visible Usage Summary Template",
    )
    visible_config = _make_config(
        project=project,
        template=visible_template,
        name="Visible Workspace Eval",
        model="visible-model",
    )
    other_ws_config, other_org_config = _make_outside_configs(project, user)

    deleted_project = Project.no_workspace_objects.create(
        name="Deleted Scope Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        deleted=True,
    )
    deleted_project_config = _make_config(
        project=deleted_project,
        template=visible_template,
        name="Deleted Project Eval",
        model="deleted-project-model",
    )
    deleted_config = _make_config(
        project=project,
        template=visible_template,
        name="Soft Deleted Eval",
        model="deleted-eval-model",
    )
    deleted_config.deleted = True
    deleted_config.save(update_fields=["deleted"])

    task = _make_task(project=project, name="Usage Summary Scope Task")
    task.evals.add(
        visible_config,
        other_ws_config,
        other_org_config,
        deleted_project_config,
        deleted_config,
    )

    response = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "include_summary": "true",
            "period": "30d",
        },
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["evals"] == [
        {
            "id": str(visible_config.id),
            "name": "Visible Workspace Eval",
            "output_type": "pass_fail",
            "template_id": str(visible_template.id),
            "model": "visible-model",
        }
    ]
    raw_body = response.content.decode()
    for hidden in (
        other_ws_config,
        other_org_config,
        deleted_project_config,
        deleted_config,
    ):
        assert str(hidden.id) not in raw_body
        assert hidden.name not in raw_body
        assert hidden.model not in raw_body
    assert str(other_ws_config.eval_template_id) not in raw_body
    assert str(other_org_config.eval_template_id) not in raw_body

    no_summary = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "include_summary": "false",
            "period": "30d",
        },
    )
    assert no_summary.status_code == status.HTTP_200_OK, no_summary.content
    assert "evals" not in no_summary.json()["result"]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_update_eval_task_preserves_other_workspace_links_and_scopes_evals_changed(
    auth_client, organization, workspace, project, user, monkeypatch
):
    """Updating task configuration evaluates evals_changed against visible
    evaluators only and preserves same-organization links across edits."""
    dispatched_eval_ids = []

    def _record_dispatch(task, *, replace_existing=False):
        assert replace_existing is True
        dispatched_eval_ids.append(
            set(
                EvalTask.no_workspace_objects.get(id=task.id).evals.values_list(
                    "id", flat=True
                )
            )
        )
        return f"eval-task-{task.id}"

    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync", _record_dispatch
    )

    template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Update Scope Template",
    )
    visible_a = _make_config(project=project, template=template, name="Visible Eval A")
    visible_b = _make_config(project=project, template=template, name="Visible Eval B")
    other_ws_config, other_org_config = _make_outside_configs(project, user)

    task = _make_task(project=project, name="Update Scope Task")
    task.evals.add(visible_a, other_ws_config, other_org_config)
    hidden_ids = {other_ws_config.id}

    # Echoing the visible evaluator while editing sampling_rate under edit_rerun
    # must succeed (evals_changed is False) and keep hidden links intact.
    row_edit = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "evals": [str(visible_a.id)],
            "sampling_rate": 50.0,
            "edit_type": "edit_rerun",
        },
        format="json",
    )
    assert row_edit.status_code == status.HTTP_200_OK, row_edit.content
    task.refresh_from_db()
    assert task.sampling_rate == 50.0
    assert set(task.evals.values_list("id", flat=True)) == {visible_a.id, *hidden_ids}
    assert dispatched_eval_ids[-1] == {visible_a.id, *hidden_ids}
    assert not task.evals.filter(pk=other_org_config.pk).exists()
    assert all(other_org_config.id not in ids for ids in dispatched_eval_ids)

    # Replacing the visible evaluator under edit_rerun updates only visible links
    # and preserves out-of-scope links.
    EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.COMPLETED)
    eval_edit = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "evals": [str(visible_b.id)],
            "edit_type": "edit_rerun",
        },
        format="json",
    )
    assert eval_edit.status_code == status.HTTP_200_OK, eval_edit.content
    assert set(task.evals.values_list("id", flat=True)) == {visible_b.id, *hidden_ids}
    assert dispatched_eval_ids[-1] == {visible_b.id, *hidden_ids}

    # Changing both visible evaluators and rows together under edit_rerun is still
    # rejected without mutating the task.
    EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.COMPLETED)
    rejected = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "evals": [str(visible_a.id)],
            "sampling_rate": 25.0,
            "edit_type": "edit_rerun",
        },
        format="json",
    )
    assert rejected.status_code == status.HTTP_400_BAD_REQUEST, rejected.content
    task.refresh_from_db()
    assert task.sampling_rate == 50.0
    assert set(task.evals.values_list("id", flat=True)) == {visible_b.id, *hidden_ids}

    # Changing both visible evaluators and rows together under fresh_run succeeds
    # and still preserves out-of-scope links.
    fresh = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "evals": [str(visible_a.id)],
            "sampling_rate": 25.0,
            "edit_type": "fresh_run",
        },
        format="json",
    )
    assert fresh.status_code == status.HTTP_200_OK, fresh.content
    task.refresh_from_db()
    assert task.sampling_rate == 25.0
    assert set(task.evals.values_list("id", flat=True)) == {visible_a.id, *hidden_ids}
    assert dispatched_eval_ids[-1] == {visible_a.id, *hidden_ids}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_update_eval_task_continuous_echoed_visible_evals_keeps_cursor(
    auth_client, organization, workspace, project, user, monkeypatch
):
    """Echoing unchanged visible evaluators on a continuous task rename does
    not trigger a spurious cursor reset when hidden links are present."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **_kw: f"eval-task-{task.id}",
    )
    template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Continuous Cursor Scope Template",
    )
    visible = _make_config(
        project=project, template=template, name="Continuous Visible Eval"
    )
    other_ws_config, _ = _make_outside_configs(project, user)
    sibling = Project.no_workspace_objects.create(
        name="Same Workspace Sibling Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    sibling_config = _make_config(
        project=sibling, template=template, name="Sibling Project Eval"
    )

    cursor = timezone.now() - timedelta(minutes=5)
    task = _make_task(
        project=project,
        run_type=RunType.CONTINUOUS,
        name="Continuous Scope Task",
    )
    task.start_time = cursor - timedelta(hours=1)
    task.continuous_cursor = cursor
    task.save(update_fields=["start_time", "continuous_cursor"])
    task.evals.add(visible, other_ws_config, sibling_config)

    response = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "name": "Continuous Scope Task Renamed",
            "evals": [str(visible.id)],
            "edit_type": "edit_rerun",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    task.refresh_from_db()
    assert task.name == "Continuous Scope Task Renamed"
    assert task.continuous_cursor == cursor
    assert set(task.evals.values_list("id", flat=True)) == {
        visible.id,
        other_ws_config.id,
        sibling_config.id,
    }


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_update_eval_task_still_rejects_requesting_other_workspace_eval(
    auth_client, organization, workspace, project, user, monkeypatch
):
    """Callers still cannot explicitly attach an evaluator from another workspace."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **_kw: f"eval-task-{task.id}",
    )
    template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Reject Outside Eval Template",
    )
    visible = _make_config(
        project=project, template=template, name="Visible Reject Check Eval"
    )
    other_ws_config, _ = _make_outside_configs(project, user)
    task = _make_task(project=project, name="Reject Outside Eval Task")
    task.evals.add(visible)

    response = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "evals": [str(other_ws_config.id)],
            "edit_type": "fresh_run",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "Eval configs not found for task project" in response.content.decode()
    assert set(task.evals.values_list("id", flat=True)) == {visible.id}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_update_eval_task_does_not_preserve_soft_deleted_eval_or_project(
    auth_client, organization, workspace, project, user, monkeypatch
):
    """Only live out-of-scope links are preserved; soft-deleted configs and
    configs belonging to soft-deleted projects are not kept."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **_kw: f"eval-task-{task.id}",
    )
    template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Deleted Cleanup Template",
    )
    visible_a = _make_config(
        project=project, template=template, name="Cleanup Visible A"
    )
    visible_b = _make_config(
        project=project, template=template, name="Cleanup Visible B"
    )
    other_ws_config, _ = _make_outside_configs(project, user)

    deleted_project = Project.no_workspace_objects.create(
        name="Cleanup Deleted Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        deleted=True,
    )
    deleted_project_config = _make_config(
        project=deleted_project,
        template=template,
        name="Cleanup Deleted Project Eval",
    )
    deleted_config = _make_config(
        project=project, template=template, name="Cleanup Deleted Eval"
    )
    deleted_config.deleted = True
    deleted_config.save(update_fields=["deleted"])

    task = _make_task(project=project, name="Cleanup Scope Task")
    task.evals.add(visible_a, other_ws_config, deleted_project_config, deleted_config)

    response = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "evals": [str(visible_b.id)],
            "edit_type": "edit_rerun",
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    stored_ids = set(
        EvalTask.evals.through.objects.filter(evaltask_id=task.id).values_list(
            "customevalconfig_id", flat=True
        )
    )
    assert stored_ids == {visible_b.id, other_ws_config.id}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_update_sampling_task_drops_cross_project_link_so_next_edit_succeeds(
    auth_client, organization, workspace, project, user, monkeypatch
):
    """A sampling task keeps only its own project's evaluators after an edit
    that sends evaluators, so a later edit without evaluators still passes the
    serializer's same-project check."""
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **_kw: f"eval-task-{task.id}",
    )
    project.trace_type = "observe"
    project.save(update_fields=["trace_type"])
    template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Sampling Link Template",
    )
    visible = _make_config(project=project, template=template, name="Sampling Eval")
    sibling = Project.no_workspace_objects.create(
        name="Sampling Sibling Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    sibling_config = _make_config(
        project=sibling, template=template, name="Sampling Sibling Eval"
    )
    now = timezone.now()
    task = EvalTask.objects.create(
        project=project,
        name="Sampling Link Task",
        filters={},
        sampling_rate=100.0,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.SPANS,
        sampling_policy={
            "version": 1,
            "sampling_unit": "session",
            "mode": "closed",
            "window": {
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now - timedelta(seconds=1)).isoformat(),
            },
            "default": {"target_n": 1},
        },
    )
    # Legacy data: a same-organization link to another project.
    task.evals.add(visible, sibling_config)

    with_evals = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "name": "Sampling Link Task Renamed",
            "evals": [str(visible.id)],
            "edit_type": "edit_rerun",
        },
        format="json",
    )
    assert with_evals.status_code == status.HTTP_200_OK, with_evals.content
    assert set(task.evals.values_list("id", flat=True)) == {visible.id}

    EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.COMPLETED)
    without_evals = auth_client.patch(
        UPDATE_URL,
        {
            "eval_task_id": str(task.id),
            "name": "Sampling Link Task Renamed Again",
            "edit_type": "edit_rerun",
        },
        format="json",
    )
    assert without_evals.status_code == status.HTTP_200_OK, without_evals.content
    task.refresh_from_db()
    assert task.name == "Sampling Link Task Renamed Again"
    assert set(task.evals.values_list("id", flat=True)) == {visible.id}


@pytest.mark.django_db
@pytest.mark.api
def test_usage_log_only_count_matches_summary_exact_and_sampled(
    auth_client, project, organization, workspace, observation_span, monkeypatch
):
    template = _make_template(
        organization=organization,
        workspace=workspace,
        name="Usage Count Consistency Template",
    )
    config = _make_config(project=project, template=template, name="Consistency Eval")
    task = EvalTask.objects.create(
        project=project,
        name="Usage Count Consistency Task",
        filters={},
        sampling_rate=100.0,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.RUNNING,
        row_type=RowType.SPANS,
    )
    task.evals.add(config)

    spans = [
        ObservationSpan(
            id=f"usage_count_span_{ordinal:03d}",
            project=observation_span.project,
            trace=observation_span.trace,
            name=f"usage count span {ordinal}",
            observation_type="llm",
            start_time=observation_span.start_time,
            end_time=observation_span.end_time,
        )
        for ordinal in range(125)
    ]
    ObservationSpan.objects.bulk_create(spans)
    EvalLogger.objects.bulk_create(
        [
            EvalLogger(
                target_type=EvalTargetType.SPAN,
                observation_span_id=span.id,
                trace_id=observation_span.trace_id,
                custom_eval_config_id=config.id,
                eval_task_id=str(task.id),
                status=EvalEntryStatus.COMPLETED,
                error=False,
                output_bool=True,
            )
            for span in spans[:120]
        ]
        + [
            EvalLogger(
                target_type=EvalTargetType.SPAN,
                observation_span_id=span.id,
                trace_id=observation_span.trace_id,
                custom_eval_config_id=config.id,
                eval_task_id=str(task.id),
                status=EvalEntryStatus.COMPLETED,
                error=True,
                output_bool=False,
            )
            for span in spans[120:]
        ]
    )

    page1 = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "period": "30d",
            "page": 1,
            "page_size": 50,
            "include_summary": "false",
        },
    )
    assert page1.status_code == status.HTTP_200_OK, page1.content
    logs1 = page1.json()["result"]["logs"]
    assert logs1["count"] == 120
    assert logs1["total_pages"] == 3
    assert logs1["count_is_lower_bound"] is False
    assert logs1["has_more"] is True

    page2 = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "period": "30d",
            "page": 2,
            "page_size": 50,
            "include_summary": "false",
        },
    )
    assert page2.status_code == status.HTTP_200_OK, page2.content
    assert page2.json()["result"]["logs"]["count"] == 120

    summary = auth_client.get(
        USAGE_URL,
        {"eval_task_id": str(task.id), "period": "30d", "page": 1, "page_size": 1},
    )
    assert summary.status_code == status.HTTP_200_OK, summary.content
    assert summary.json()["result"]["stats"]["runs_period"] == logs1["count"]

    deep_log_only = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "period": "30d",
            "page": 100,
            "page_size": 50,
            "include_summary": "false",
        },
    )
    assert deep_log_only.status_code == status.HTTP_200_OK, deep_log_only.content
    deep_logs = deep_log_only.json()["result"]["logs"]
    assert deep_logs["current_page"] == 3
    assert deep_logs["total_pages"] == 3
    assert deep_logs["count"] == 120
    assert len(deep_logs["results"]) == 20
    assert deep_logs["has_more"] is False

    # Sampled cap boundary: cap at 10 rows when 120 exist.
    import tracer.views.eval_task as eval_task_view

    monkeypatch.setattr(eval_task_view, "_USAGE_AGGREGATION_ROW_LIMIT", 10)

    sampled_p1 = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "period": "30d",
            "page": 1,
            "page_size": 5,
            "include_summary": "false",
        },
    )
    assert sampled_p1.status_code == status.HTTP_200_OK, sampled_p1.content
    sampled_logs1 = sampled_p1.json()["result"]["logs"]
    assert sampled_logs1["count"] == 10
    assert sampled_logs1["count_is_lower_bound"] is True

    sampled_p3 = auth_client.get(
        USAGE_URL,
        {
            "eval_task_id": str(task.id),
            "period": "30d",
            "page": 3,
            "page_size": 5,
            "include_summary": "false",
        },
    )
    assert sampled_p3.status_code == status.HTTP_200_OK, sampled_p3.content
    sampled_logs3 = sampled_p3.json()["result"]["logs"]
    assert sampled_logs3["count"] == 16
    assert sampled_logs3["count_is_lower_bound"] is True

    sampled_summary_deep = auth_client.get(
        USAGE_URL,
        {"eval_task_id": str(task.id), "period": "30d", "page": 100, "page_size": 5},
    )
    assert sampled_summary_deep.status_code == status.HTTP_400_BAD_REQUEST
    assert "out of range" in str(sampled_summary_deep.json()).lower()
