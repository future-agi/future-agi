import uuid
from datetime import timedelta

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion, ProjectVersionWinner
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.tests.test_analysis_retention import instant


def make_same_org_other_workspace_run(organization, user):
    suffix = uuid.uuid4().hex[:8]
    other_workspace = Workspace.objects.create(
        name=f"Other Project Version Workspace {suffix}",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_project = Project.objects.create(
        name=f"Other Project Version Project {suffix}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={},
    )
    other_project_version = ProjectVersion.objects.create(
        project=other_project,
        name=f"Other Run {suffix}",
        version="v1",
        metadata={},
        config=[],
    )
    other_trace = Trace.objects.create(
        project=other_project,
        project_version=other_project_version,
        name=f"Other Trace {suffix}",
        input={"prompt": "hidden"},
        output={"response": "hidden"},
    )
    other_span = ObservationSpan.objects.create(
        id=f"other_project_version_span_{suffix}",
        project=other_project,
        project_version=other_project_version,
        trace=other_trace,
        name="Other Project Version Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=3),
        end_time=timezone.now(),
        latency_ms=250,
        cost=0.02,
        status="OK",
    )
    return (
        other_workspace,
        other_project,
        other_project_version,
        other_trace,
        other_span,
    )


def _delete_version(client: APIClient, version: ProjectVersion, *, bulk: bool) -> None:
    if bulk:
        response = client.post(
            "/tracer/project-version/delete_runs/",
            {"ids": [str(version.pk)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["deleted_ids"] == [str(version.pk)]
    else:
        response = client.delete(f"/tracer/project-version/{version.pk}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT


def _span(trace: Trace, version: ProjectVersion | None = None) -> ObservationSpan:
    return ObservationSpan.objects.create(
        id=str(uuid.uuid4()),
        project_id=trace.project_id,
        project_version=version,
        trace=trace,
        name="Sample span",
        observation_type="llm",
    )


def _span_membership(
    issue: TraceErrorGroup, span: ObservationSpan, config: CustomEvalConfig
) -> ErrorClusterTraces:
    result = EvalLogger.objects.create(
        trace_id=span.trace_id,
        observation_span=span,
        custom_eval_config=config,
    )
    return ErrorClusterTraces.objects.create(
        cluster=issue,
        trace_id=span.trace_id,
        span=span,
        eval_logger=result,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestProjectVersionWorkspaceScopeAPI:
    def test_create_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user
    ):
        _, other_project, _, _, _ = make_same_org_other_workspace_run(
            organization, user
        )

        response = auth_client.post(
            "/tracer/project-version/",
            {
                "project": str(other_project.id),
                "name": "Cross Workspace Run",
                "metadata": {},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ProjectVersion.no_workspace_objects.filter(
            project=other_project,
            name="Cross Workspace Run",
        ).exists()

    def test_patch_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user, project_version
    ):
        _, other_project, _, _, _ = make_same_org_other_workspace_run(
            organization, user
        )

        response = auth_client.patch(
            f"/tracer/project-version/{project_version.id}/",
            {"project": str(other_project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        project_version.refresh_from_db()
        assert project_version.project_id != other_project.id

    def test_custom_actions_reject_same_org_other_workspace_project_or_run(
        self, auth_client, organization, user
    ):
        _, other_project, other_project_version, _, _ = (
            make_same_org_other_workspace_run(organization, user)
        )

        list_response = auth_client.get(
            "/tracer/project-version/list_runs/",
            {"project_id": str(other_project.id)},
        )
        export_response = auth_client.post(
            "/tracer/project-version/get_export_data/",
            {
                "project_id": str(other_project.id),
                "runs_ids": [str(other_project_version.id)],
            },
            format="json",
        )
        winner_response = auth_client.post(
            "/tracer/project-version/project_version_winner/",
            {
                "project_id": str(other_project.id),
                "config": {"avg_latency_ms": 1},
            },
            format="json",
        )
        insight_response = auth_client.get(
            "/tracer/project-version/get_run_insights/",
            {"project_version_id": str(other_project_version.id)},
        )
        config_response = auth_client.post(
            "/tracer/project-version/update_project_version_config/",
            {
                "project_version_id": str(other_project_version.id),
                "visibility": {"latency": False},
            },
            format="json",
        )
        annotation_response = auth_client.post(
            "/tracer/project-version/add_annotations/",
            {
                "project_version_id": str(other_project_version.id),
                "annotation_values": {},
            },
            format="json",
        )

        assert list_response.status_code == status.HTTP_400_BAD_REQUEST
        assert export_response.status_code == status.HTTP_400_BAD_REQUEST
        assert winner_response.status_code == status.HTTP_400_BAD_REQUEST
        assert insight_response.status_code == status.HTTP_400_BAD_REQUEST
        assert config_response.status_code == status.HTTP_400_BAD_REQUEST
        assert annotation_response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ProjectVersionWinner.no_workspace_objects.filter(
            project=other_project
        ).exists()

    def test_delete_runs_does_not_delete_same_org_other_workspace_run(
        self, auth_client, organization, user
    ):
        _, _, other_project_version, other_trace, other_span = (
            make_same_org_other_workspace_run(organization, user)
        )

        response = auth_client.post(
            "/tracer/project-version/delete_runs/",
            {"ids": [str(other_project_version.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["deleted_ids"] == []
        other_project_version.refresh_from_db()
        other_trace.refresh_from_db()
        other_span.refresh_from_db()
        assert other_project_version.deleted is False
        assert other_trace.deleted is False
        assert other_span.deleted is False

    @pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
    def test_delete_cascades_visible_run_traces_and_spans(
        self, auth_client, project_version, trace, custom_eval_config, bulk
    ):
        observation_span = _span(trace, project_version)
        result = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
        )

        _delete_version(auth_client, project_version, bulk=bulk)

        assert ProjectVersion.all_objects.get(id=project_version.id).deleted is True
        assert Trace.all_objects.get(id=trace.id).deleted is True
        assert ObservationSpan.all_objects.get(id=observation_span.id).deleted is True
        assert EvalLogger.all_objects.get(id=result.id).deleted is True

    @pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
    def test_delete_retires_only_evaluations_of_version_spans(
        self,
        auth_client,
        project,
        project_version,
        custom_eval_config,
        organization,
        user,
        bulk,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        trace = Trace.objects.create(project=project, name="Retained trace")
        source = _span(trace, project_version)
        sibling = _span(trace)
        issue = TraceErrorGroup.objects.create(
            project=project,
            cluster_id="span-evals",
            error_type="eval",
            source=ClusterSource.EVAL,
            eval_target_type="span",
            error_count=2,
            total_events=2,
            unique_traces=1,
        )
        member = _span_membership(issue, source, custom_eval_config)
        sibling_member = _span_membership(issue, sibling, custom_eval_config)
        unowned = EvalLogger.objects.create(trace=trace, observation_span=source)
        _, other_project, other_version, other_trace, other_span = (
            make_same_org_other_workspace_run(organization, user)
        )
        other_span.project_version = project_version
        other_span.save(update_fields=["project_version"])
        other_config = CustomEvalConfig.objects.create(
            project=other_project,
            eval_template=custom_eval_config.eval_template,
        )
        other_issue = TraceErrorGroup.objects.create(
            project=other_project,
            cluster_id="other-span-evals",
            error_type="eval",
            source=ClusterSource.EVAL,
            eval_target_type="span",
            error_count=1,
            total_events=1,
            unique_traces=1,
        )
        other_member = _span_membership(other_issue, source, other_config)

        parallel_trace = Trace.objects.create(project=project, name="Parallel trace")
        parallel_span = _span(parallel_trace, project_version)
        parallel_result = EvalLogger.objects.create(
            trace=parallel_trace,
            observation_span_id=source.pk,
            custom_eval_config=custom_eval_config,
        )
        now = timezone.now()
        task, run, row = instant(project, now, unit="spans", row_id=source.pk)
        sibling_copy = instant(project, now, unit="spans", row_id=sibling.pk)
        InstantEvalRow.objects.filter(pk__in=[row.pk, sibling_copy[2].pk]).update(
            trace_id=str(trace.pk)
        )
        parallel_copy = instant(project, now, unit="spans", row_id=source.pk)
        InstantEvalRow.objects.filter(pk=parallel_copy[2].pk).update(
            trace_id=str(parallel_trace.pk)
        )
        other_unit = instant(project, now, unit="traces", row_id=source.pk)
        other_copy = instant(other_project, now, unit="spans", row_id=source.pk)
        # The version delete retires every in-flight run of its project; these
        # finished copies show which materialized copies match the version span.
        EvalTask._base_manager.filter(
            pk__in=[task.pk, sibling_copy[0].pk, parallel_copy[0].pk, other_unit[0].pk]
        ).update(status=EvalTaskStatus.COMPLETED)
        paused: list[str] = []
        monkeypatch.setattr(
            "tracer.services.project_deletion._pause_eval_task_workflows", paused.extend
        )
        with django_capture_on_commit_callbacks(execute=True):
            _delete_version(auth_client, project_version, bulk=bulk)

        for retired in (
            project_version,
            source,
            parallel_span,
            member,
            member.eval_logger,
        ):
            retired.refresh_from_db()
            assert retired.deleted is True
            assert retired.deleted_at is not None
        issue.refresh_from_db()
        assert (issue.error_count, issue.total_events, issue.unique_traces) == (1, 1, 1)
        for retained in (
            issue,
            trace,
            sibling,
            sibling_member,
            sibling_member.eval_logger,
            other_project,
            other_version,
            other_trace,
            other_span,
            other_issue,
            other_member,
            other_member.eval_logger,
            parallel_trace,
            parallel_result,
            unowned,
        ):
            retained.refresh_from_db()
            assert retained.deleted is False
        assert other_issue.error_count == other_issue.total_events == 1
        assert other_issue.unique_traces == 1

        task.refresh_from_db()
        run.refresh_from_db()
        assert task.deleted and task.status == EvalTaskStatus.DELETED
        assert run.cancelled_at is not None and run.answers_version == 1
        # Soft delete only: the retired task's rows and answers stay; reads
        # resolve the task (deleted=False) first.
        assert InstantEvalRow.objects.filter(task=task).exists()
        assert InstantEvalAnswer.objects.filter(task=task).exists()
        assert paused == [str(task.pk)]
        for (kept_task, kept_run, kept_row), kept_status in (
            (sibling_copy, EvalTaskStatus.COMPLETED),
            (parallel_copy, EvalTaskStatus.COMPLETED),
            (other_unit, EvalTaskStatus.COMPLETED),
            (other_copy, EvalTaskStatus.RUNNING),
        ):
            kept_task.refresh_from_db()
            kept_run.refresh_from_db()
            assert not kept_task.deleted and kept_task.status == kept_status
            assert kept_run.cancelled_at is None and kept_run.answers_version == 0
            assert InstantEvalRow.objects.filter(pk=kept_row.pk).exists()
            assert InstantEvalAnswer.objects.filter(row=kept_row).exists()

    @pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
    def test_delete_version_only_spans_advances_generation_and_retires_in_flight_run(
        self,
        auth_client,
        project,
        project_version,
        organization,
        user,
        bulk,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        trace = Trace.objects.create(project=project, name="Retained trace")
        span = _span(trace, project_version)
        assert not Trace.all_objects.filter(project_version=project_version).exists()
        now = timezone.now()
        # The run is reading the version span and has not written its row yet,
        # so no materialized copy names the span.
        task, run, _ = instant(project, now, unit="spans", row_id=span.pk)
        InstantEvalAnswer.objects.filter(task=task).delete()
        InstantEvalRow.objects.filter(task=task).delete()
        _, other_project, _, _, _ = make_same_org_other_workspace_run(
            organization, user
        )
        other_task, other_run, other_row = instant(other_project, now)
        paused: list[str] = []
        monkeypatch.setattr(
            "tracer.services.project_deletion._pause_eval_task_workflows", paused.extend
        )
        with django_capture_on_commit_callbacks(execute=True):
            _delete_version(auth_client, project_version, bulk=bulk)

        project.refresh_from_db()
        other_project.refresh_from_db()
        assert project.analysis_source_generation == 1
        assert other_project.analysis_source_generation == 0
        span.refresh_from_db()
        trace.refresh_from_db()
        assert span.deleted is True
        assert trace.deleted is False
        task.refresh_from_db()
        run.refresh_from_db()
        assert task.deleted is True and task.status == EvalTaskStatus.DELETED
        assert run.cancelled_at is not None and run.answers_version == 1
        assert paused == [str(task.pk)]
        other_task.refresh_from_db()
        other_run.refresh_from_db()
        assert other_task.deleted is False
        assert other_task.status == EvalTaskStatus.RUNNING
        assert other_run.cancelled_at is None and other_run.answers_version == 0
        assert InstantEvalRow.objects.filter(pk=other_row.pk).exists()

    @pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
    @pytest.mark.parametrize(
        ("role", "level"),
        [
            (OrganizationRoles.MEMBER, Level.MEMBER),
            (OrganizationRoles.ADMIN, Level.ADMIN),
        ],
        ids=["member", "admin"],
    )
    def test_delete_without_workspace_requires_organization_wide_access(
        self,
        organization,
        user,
        project_version,
        trace,
        custom_eval_config,
        role,
        level,
        bulk,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        OrganizationMembership.no_workspace_objects.filter(
            organization=organization,
            user=user,
        ).update(role=role, level=level)
        span = _span(trace, project_version)
        result = EvalLogger.objects.create(
            observation_span=span,
            trace=trace,
            custom_eval_config=custom_eval_config,
        )
        task, run, row = instant(
            trace.project,
            span.created_at,
            unit="spans",
            row_id=span.pk,
        )

        factory = APIRequestFactory()
        if bulk:
            request = factory.post(
                "/tracer/project-version/delete_runs/",
                {"ids": [str(project_version.pk)]},
                format="json",
            )
        else:
            request = factory.delete(f"/tracer/project-version/{project_version.pk}/")
        request.organization = organization
        request.workspace = None
        force_authenticate(request, user=user)
        route = resolve(request.path)
        paused: list[str] = []
        monkeypatch.setattr(
            "tracer.services.project_deletion._pause_eval_task_workflows", paused.extend
        )
        with django_capture_on_commit_callbacks(execute=True):
            response = route.func(request, **route.kwargs)

        allowed = level == Level.ADMIN
        assert paused == ([str(task.pk)] if allowed else [])
        if allowed:
            assert response.status_code == (
                status.HTTP_200_OK if bulk else status.HTTP_204_NO_CONTENT
            )
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN
        for obj in (project_version, trace, span, result, task):
            obj.refresh_from_db()
            assert obj.deleted is allowed
        run.refresh_from_db()
        assert (run.cancelled_at is not None) is allowed
        assert run.answers_version == int(allowed)
        assert (task.status == EvalTaskStatus.DELETED) is allowed
        # Soft delete only: the retired task's rows and answers stay; reads
        # resolve the task (deleted=False) first.
        assert InstantEvalRow.objects.filter(pk=row.pk).exists()
        assert InstantEvalAnswer.objects.filter(row=row).exists()

    @pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
    def test_delete_empty_version_preserves_populated_version(
        self, auth_client, project, project_version, trace, bulk
    ):
        empty = ProjectVersion.objects.create(
            project=project,
            version="v2",
            name="Empty",
        )
        span = _span(trace, project_version)
        task, run, row = instant(project, span.created_at, unit="spans", row_id=span.pk)

        _delete_version(auth_client, empty, bulk=bulk)

        empty.refresh_from_db()
        assert empty.deleted and empty.deleted_at is not None
        for retained in (project_version, trace, span, task):
            retained.refresh_from_db()
            assert retained.deleted is False
        run.refresh_from_db()
        assert run.cancelled_at is None and run.answers_version == 0
        assert InstantEvalRow.objects.filter(pk=row.pk).exists()
        assert InstantEvalAnswer.objects.filter(row=row).exists()
