"""Moving a span to another project clears or validates its eval configuration."""

import uuid
from contextlib import contextmanager
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.views.observation_span import ObservationSpanView

pytestmark = pytest.mark.django_db

SPAN_URL = "/tracer/observation-span/"


@contextmanager
def _bound_without_workspace(organization):
    """Bind ``organization`` and no workspace, as org-admin requests without a
    workspace header do; ``force_authenticate`` binds neither."""
    original = APIView.initial

    def initial(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return original(view, request, *args, **kwargs)

    with mock.patch.object(APIView, "initial", initial):
        yield


def _make_config(project, eval_template, name):
    return CustomEvalConfig.no_workspace_objects.create(
        name=name,
        project=project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )


def _make_span(project, trace, *, custom_eval_config=None):
    return ObservationSpan.no_workspace_objects.create(
        id=f"move_span_{uuid.uuid4().hex[:8]}",
        project=project,
        trace=trace,
        custom_eval_config=custom_eval_config,
        name="Move Span",
        observation_type="llm",
        start_time=timezone.now(),
        end_time=timezone.now(),
    )


def _make_eval_log(span, trace, *, custom_eval_config=None, deleted=False):
    return EvalLogger.no_workspace_objects.create(
        trace=trace,
        observation_span=span,
        custom_eval_config=custom_eval_config,
        deleted=deleted,
    )


class TestSpanProjectMoveEvalConfig:
    def test_patch_move_omitting_eval_config_clears_old_project_config(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace, custom_eval_config=source_config)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {"project": str(observe_project.id), "trace": str(dest_trace.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == observe_project.id
        assert updated.trace_id == dest_trace.id
        assert updated.custom_eval_config_id is None

    def test_put_move_omitting_eval_config_clears_old_project_config(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Put Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Put Trace"
        )
        span = _make_span(project, trace, custom_eval_config=source_config)

        response = auth_client.put(
            f"{SPAN_URL}{span.id}/",
            {
                "project": str(observe_project.id),
                "trace": str(dest_trace.id),
                "name": "Moved Span",
                "observation_type": "llm",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == observe_project.id
        assert updated.trace_id == dest_trace.id
        assert updated.custom_eval_config_id is None

    def test_patch_move_with_destination_project_eval_config_sets_it(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Eval")
        dest_config = _make_config(observe_project, eval_template, "Destination Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace, custom_eval_config=source_config)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {
                "project": str(observe_project.id),
                "trace": str(dest_trace.id),
                "custom_eval_config": str(dest_config.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == observe_project.id
        assert updated.custom_eval_config_id == dest_config.id

    def test_patch_move_with_old_project_eval_config_is_rejected(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace, custom_eval_config=source_config)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {
                "project": str(observe_project.id),
                "trace": str(dest_trace.id),
                "custom_eval_config": str(source_config.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "custom_eval_config" in response.data["details"]
        unchanged = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert unchanged.project_id == project.id
        assert unchanged.trace_id == trace.id
        assert unchanged.custom_eval_config_id == source_config.id

    def test_patch_move_keeps_stored_eval_config_already_in_destination_project(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        dest_config = _make_config(observe_project, eval_template, "Destination Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace, custom_eval_config=dest_config)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {"project": str(observe_project.id), "trace": str(dest_trace.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == observe_project.id
        assert updated.custom_eval_config_id == dest_config.id

    def test_patch_move_refuses_when_live_eval_log_references_other_project_config(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Log Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace)
        _make_eval_log(span, trace, custom_eval_config=source_config)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {"project": str(observe_project.id), "trace": str(dest_trace.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "project" in response.data["details"]
        unchanged = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert unchanged.project_id == project.id
        assert unchanged.trace_id == trace.id

    def test_patch_move_allows_live_eval_log_with_null_config(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace, custom_eval_config=source_config)
        _make_eval_log(span, trace, custom_eval_config=None)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {"project": str(observe_project.id), "trace": str(dest_trace.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == observe_project.id
        assert updated.custom_eval_config_id is None

    def test_patch_move_allows_deleted_and_destination_config_eval_logs(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Eval")
        dest_config = _make_config(observe_project, eval_template, "Destination Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace, custom_eval_config=source_config)
        _make_eval_log(span, trace, custom_eval_config=source_config, deleted=True)
        _make_eval_log(span, trace, custom_eval_config=dest_config, deleted=False)

        response = auth_client.patch(
            f"{SPAN_URL}{span.id}/",
            {"project": str(observe_project.id), "trace": str(dest_trace.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == observe_project.id
        assert updated.custom_eval_config_id is None

    def test_same_project_patch_succeeds_when_other_project_live_eval_log_exists(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Source Eval")
        other_config = _make_config(observe_project, eval_template, "Other Eval")
        span = _make_span(project, trace, custom_eval_config=source_config)
        _make_eval_log(span, trace, custom_eval_config=other_config)

        for payload in (
            {"name": "Renamed Span"},
            {"project": str(project.id), "name": "Renamed Same Project"},
        ):
            response = auth_client.patch(
                f"{SPAN_URL}{span.id}/", payload, format="json"
            )
            assert response.status_code == status.HTTP_200_OK, response.data

        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == project.id
        assert updated.name == "Renamed Same Project"
        assert updated.custom_eval_config_id == source_config.id

    def test_patch_move_rechecks_live_eval_log_inside_save_transaction(
        self, auth_client, project, trace, observe_project, eval_template
    ):
        source_config = _make_config(project, eval_template, "Inline Eval")
        dest_trace = Trace.no_workspace_objects.create(
            project=observe_project, name="Destination Trace"
        )
        span = _make_span(project, trace)

        original_save = ObservationSpanView._save_span

        def save_after_inline_eval(view, serializer, **fields):
            _make_eval_log(span, trace, custom_eval_config=source_config)
            return original_save(view, serializer, **fields)

        with mock.patch.object(
            ObservationSpanView, "_save_span", save_after_inline_eval
        ):
            response = auth_client.patch(
                f"{SPAN_URL}{span.id}/",
                {"project": str(observe_project.id), "trace": str(dest_trace.id)},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "project" in response.data["details"]
        unchanged = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert unchanged.project_id == project.id
        assert unchanged.trace_id == trace.id


class TestSpanCrossWorkspaceProjectMoveEvalConfig:
    def _make_other_workspace_target(self, organization, user):
        suffix = uuid.uuid4().hex[:8]
        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Second Workspace {suffix}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_project = Project.no_workspace_objects.create(
            name=f"Second Workspace Project {suffix}",
            organization=organization,
            workspace=other_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        other_trace = Trace.no_workspace_objects.create(
            project=other_project, name=f"Second Workspace Trace {suffix}"
        )
        return other_workspace, other_project, other_trace

    def test_cross_workspace_move_clears_source_workspace_eval_config(
        self, api_client, user, organization, project, trace, eval_template
    ):
        _, other_project, other_trace = self._make_other_workspace_target(
            organization, user
        )
        source_config = _make_config(project, eval_template, "Workspace A Eval")
        span = _make_span(project, trace, custom_eval_config=source_config)

        api_client.force_authenticate(user=user)
        with _bound_without_workspace(organization):
            response = api_client.patch(
                f"{SPAN_URL}{span.id}/",
                {"project": str(other_project.id), "trace": str(other_trace.id)},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == other_project.id
        assert updated.trace_id == other_trace.id
        assert updated.custom_eval_config_id is None

    def test_cross_workspace_move_refuses_source_workspace_eval_config(
        self, api_client, user, organization, project, trace, eval_template
    ):
        _, other_project, other_trace = self._make_other_workspace_target(
            organization, user
        )
        source_config = _make_config(project, eval_template, "Workspace A Eval")
        span = _make_span(project, trace, custom_eval_config=source_config)

        api_client.force_authenticate(user=user)
        with _bound_without_workspace(organization):
            response = api_client.patch(
                f"{SPAN_URL}{span.id}/",
                {
                    "project": str(other_project.id),
                    "trace": str(other_trace.id),
                    "custom_eval_config": str(source_config.id),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "custom_eval_config" in response.data["details"]
        unchanged = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert unchanged.project_id == project.id
        assert unchanged.custom_eval_config_id == source_config.id

    def test_cross_workspace_move_accepts_destination_workspace_eval_config(
        self, api_client, user, organization, project, trace, eval_template
    ):
        _, other_project, other_trace = self._make_other_workspace_target(
            organization, user
        )
        source_config = _make_config(project, eval_template, "Workspace A Eval")
        dest_config = _make_config(other_project, eval_template, "Workspace B Eval")
        span = _make_span(project, trace, custom_eval_config=source_config)

        api_client.force_authenticate(user=user)
        with _bound_without_workspace(organization):
            response = api_client.patch(
                f"{SPAN_URL}{span.id}/",
                {
                    "project": str(other_project.id),
                    "trace": str(other_trace.id),
                    "custom_eval_config": str(dest_config.id),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data
        updated = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert updated.project_id == other_project.id
        assert updated.custom_eval_config_id == dest_config.id

    def test_cross_workspace_move_refuses_source_workspace_live_eval_log(
        self, api_client, user, organization, project, trace, eval_template
    ):
        _, other_project, other_trace = self._make_other_workspace_target(
            organization, user
        )
        source_config = _make_config(project, eval_template, "Workspace A Log Eval")
        span = _make_span(project, trace)
        _make_eval_log(span, trace, custom_eval_config=source_config)

        api_client.force_authenticate(user=user)
        with _bound_without_workspace(organization):
            response = api_client.patch(
                f"{SPAN_URL}{span.id}/",
                {"project": str(other_project.id), "trace": str(other_trace.id)},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
        assert "project" in response.data["details"]
        unchanged = ObservationSpan._base_manager.using("default").get(id=span.id)
        assert unchanged.project_id == project.id
        assert unchanged.trace_id == trace.id
