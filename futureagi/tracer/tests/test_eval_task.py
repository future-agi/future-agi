"""
EvalTask API Tests

Tests for /tracer/eval-task/ endpoints.
"""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Lock

import pytest
from django.conf import settings
from django.db import OperationalError, close_old_connections, connection, connections
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.temporal.eval_tasks import client as workflow_client
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskLogger, EvalTaskStatus, RunType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.project import Project
from tracer.selectors.eval_tasks.row_resolver import eval_metric_filter_ids
from tracer.selectors.eval_tasks.stranded import (
    automatic_recovery_eligibility,
    find_stranded_tasks,
)
from tracer.serializers.eval_task import EvalTaskSerializer
from tracer.services.eval_tasks.recovery import recover_task
from tracer.views import eval_task as eval_task_views
from tracer.views.eval_task import EvalTaskView

AUTH_REQUIRED_STATUS_CODES = (
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
)


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


def make_other_workspace_eval_task(project, user, custom_eval_config):
    other_workspace = Workspace.objects.create(
        name="Other Eval Task Workspace",
        organization=project.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_project = Project.objects.create(
        name="Other Eval Task Project",
        organization=project.organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    task = EvalTask.objects.create(
        project=other_project,
        name="Other Workspace Eval Task",
        run_type="continuous",
        sampling_rate=100,
        status=EvalTaskStatus.COMPLETED,
    )
    task.evals.add(custom_eval_config)
    return task


def make_custom_eval_config_for_project(project, custom_eval_config, name):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=custom_eval_config.eval_template,
        config=custom_eval_config.config or {},
        mapping=custom_eval_config.mapping or {},
        filters={},
    )


def make_logs_entries(task, observation_span, base_config, rows):
    """One entry per row (oldest first), each on its own eval config.

    A row may set ``created_at``; otherwise rows are one minute apart.
    """
    now = timezone.now()
    for index, row in enumerate(rows):
        fields = dict(row)
        created_at = fields.pop(
            "created_at", now - timedelta(minutes=len(rows) - index)
        )
        config = make_custom_eval_config_for_project(
            task.project, base_config, f"Logs Window Eval {index}"
        )
        entry = EvalLogger.objects.create(
            eval_task_id=str(task.id),
            observation_span=observation_span,
            trace=observation_span.trace,
            custom_eval_config=config,
            **fields,
        )
        EvalLogger.objects.filter(id=entry.id).update(created_at=created_at)


ERRORED_ENTRY = {
    "status": EvalEntryStatus.ERRORED,
    "error": True,
    "error_message": "Error during evaluation: boom",
}
WARNED_ENTRY = {
    "status": EvalEntryStatus.COMPLETED,
    "output_metadata": {
        "warnings": [
            {
                "type": "partial_input",
                "empty_keys": ["context"],
                "filled_keys": ["input"],
                "message": "Some inputs were empty.",
            }
        ]
    },
}


class _RecordingLogger:
    def __init__(self):
        self.events = []

    def __getattr__(self, level):
        def record(event, *args, **kwargs):
            self.events.append((level, event, kwargs))

        return record


def make_sibling_project(project):
    return Project.objects.create(
        name="Sibling project",
        organization=project.organization,
        workspace=project.workspace,
        model_type=project.model_type,
        trace_type="observe",
    )


def make_outside_project(project, user, boundary):
    """A project in another workspace of the same or of another organization."""
    organization = (
        Organization.objects.create(name="Outside Eval Task Organization")
        if boundary == "organization"
        else project.organization
    )
    workspace = Workspace.objects.create(
        name="Outside Eval Task Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return Project.objects.create(
        name="Outside Eval Task Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def task_links_config(eval_task, config):
    return eval_task.evals.through.objects.filter(
        evaltask_id=eval_task.pk, customevalconfig_id=config.pk
    ).exists()


def full_detail_payload(eval_task, project, evals):
    return {
        "project": str(project.pk),
        "name": eval_task.name,
        "sampling_rate": 100,
        "run_type": "continuous",
        "evals": [str(config.pk) for config in evals],
    }


_PRIVATE_DB_ERROR = "Code: 159. DB::Exception: private stack and query text"


def _raise_private_db_error(*_args, **_kwargs):
    raise RuntimeError(_PRIVATE_DB_ERROR)


def _assert_sanitized(response, expected_message: str, status_code: int = 400):
    rendered = response.content.decode()
    assert response.status_code == status_code
    assert expected_message in rendered
    assert _PRIVATE_DB_ERROR not in rendered


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskCreateAPI:
    """Tests for POST /tracer/eval-task/ endpoint."""

    def test_create_eval_task_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "New Eval Task",
                "run_type": "continuous",
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_create_eval_task_success(self, auth_client, project, custom_eval_config):
        """Create a new eval task."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "New Eval Task",
                "run_type": "continuous",
                "sampling_rate": 1.0,
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "id" in data

    def test_create_internal_error_is_sanitized(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        monkeypatch.setattr(
            EvalTaskView,
            "_invalid_eval_ids_for_project",
            _raise_private_db_error,
        )

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Sanitized create",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )

        _assert_sanitized(
            response,
            "Evaluation task could not be created",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_create_eval_task_missing_project(self, auth_client):
        """Create eval task fails without project."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "name": "No Project Task",
                "run_type": "continuous",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_eval_task_rejects_other_workspace_project(
        self, auth_client, project, user, custom_eval_config
    ):
        """Task creation should not accept a project outside the active workspace."""
        other_task = make_other_workspace_eval_task(project, user, custom_eval_config)

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(other_task.project_id),
                "name": "Cross Workspace Eval Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_eval_task_rejects_other_project_eval_config(
        self, auth_client, project, custom_eval_config
    ):
        """Task eval configs must belong to the selected task project."""
        other_project = Project.objects.create(
            name="Other Visible Eval Config Project",
            organization=project.organization,
            workspace=project.workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_config = make_custom_eval_config_for_project(
            other_project, custom_eval_config, "Other Project Eval Config"
        )

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Cross Project Eval Config Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(other_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_rejects_filter_eval_metric_from_other_project(
        self, auth_client, project, custom_eval_config
    ):
        """Create rejects EVAL_METRIC filter ids belonging to another project."""
        project_b = make_sibling_project(project)
        eval_b = make_custom_eval_config_for_project(
            project_b, custom_eval_config, "Project B Eval Config"
        )
        before_count = EvalTask.objects.count()

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project_b.id),
                "name": "Cross Project Eval Filter Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(eval_b.id)],
                "filters": {
                    "project_id": str(project_b.id),
                    "filters": [
                        {
                            "column_id": str(custom_eval_config.id),
                            "filter_config": {
                                "col_type": "EVAL_METRIC",
                                "filter_type": "number",
                                "filter_op": "greater_than",
                                "filter_value": 0,
                            },
                        }
                    ],
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert str(custom_eval_config.id) in response.content.decode()
        assert EvalTask.objects.count() == before_count

    def test_create_accepts_filter_eval_metric_from_same_project(
        self, auth_client, project, custom_eval_config
    ):
        """Create accepts an EVAL_METRIC filter pointing at the task's own project."""
        project_b = make_sibling_project(project)
        eval_b = make_custom_eval_config_for_project(
            project_b, custom_eval_config, "Project B Same Eval Config"
        )

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project_b.id),
                "name": "Same Project Eval Filter Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(eval_b.id)],
                "filters": {
                    "project_id": str(project_b.id),
                    "filters": [
                        {
                            "column_id": str(eval_b.id),
                            "filter_config": {
                                "col_type": "EVAL_METRIC",
                                "filter_type": "number",
                                "filter_op": "greater_than",
                                "filter_value": 0,
                            },
                        }
                    ],
                },
            },
            format="json",
        )

        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        )

    def test_create_accepts_filter_eval_metric_by_template_id(
        self, auth_client, project, custom_eval_config
    ):
        """Create accepts an EVAL_METRIC filter keyed by an active template id."""
        project_b = make_sibling_project(project)
        eval_b = make_custom_eval_config_for_project(
            project_b, custom_eval_config, "Project B Template Eval Config"
        )

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project_b.id),
                "name": "Template Id Eval Filter Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(eval_b.id)],
                "filters": {
                    "project_id": str(project_b.id),
                    "filters": [
                        {
                            "column_id": str(eval_b.eval_template_id),
                            "filter_config": {
                                "col_type": "EVAL_METRIC",
                                "filter_type": "number",
                                "filter_op": "greater_than",
                                "filter_value": 0,
                            },
                        }
                    ],
                },
            },
            format="json",
        )

        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        )

    def test_create_rejects_non_uuid_filter_eval_metric(
        self, auth_client, project, custom_eval_config
    ):
        """Non-UUID EVAL_METRIC filter column_id returns 400 rather than 500."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Non UUID Eval Filter Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(custom_eval_config.id)],
                "filters": {
                    "project_id": str(project.id),
                    "filters": [
                        {
                            "column_id": "not-a-uuid",
                            "filter_config": {
                                "col_type": "EVAL_METRIC",
                                "filter_type": "number",
                                "filter_op": "greater_than",
                                "filter_value": 0,
                            },
                        }
                    ],
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not-a-uuid" in response.content.decode()

    def test_create_rejects_malformed_filter_entries(
        self, auth_client, project, custom_eval_config
    ):
        """Non-object entries in task filters return 400 with validation error."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Malformed Filter Entries Task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(custom_eval_config.id)],
                "filters": {"filters": ["x"]},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Filter item must be an object." in response.content.decode()

    @pytest.mark.parametrize("bad_column_id", ["other_project", "not-a-uuid"])
    def test_create_eval_task_helper_rejects_unmatchable_filter_eval_metric(
        self, user, project, custom_eval_config, bad_column_id
    ):
        """Public create_eval_task helper rejects cross-project and non-UUID filters."""
        project_b = make_sibling_project(project)
        eval_b = make_custom_eval_config_for_project(
            project_b, custom_eval_config, "Project B Public Helper Eval"
        )
        column_id = (
            str(custom_eval_config.id)
            if bad_column_id == "other_project"
            else bad_column_id
        )
        request = APIRequestFactory().post("/tracer/eval-task/")
        request.user = user
        request.organization = project.organization
        request.workspace = project.workspace
        app_view = EvalTaskView(
            request=request,
            args=(),
            kwargs={},
            format_kwarg=None,
            action="create",
        )

        with pytest.raises(eval_task_views.EvalTaskCreateRefused) as exc_info:
            eval_task_views.create_eval_task(
                app_view,
                {
                    "project": str(project_b.id),
                    "name": "Public Helper Invalid Filter",
                    "run_type": "continuous",
                    "sampling_rate": 100,
                    "evals": [str(eval_b.id)],
                    "filters": {
                        "project_id": str(project_b.id),
                        "filters": [
                            {
                                "column_id": column_id,
                                "filter_config": {
                                    "col_type": "EVAL_METRIC",
                                    "filter_type": "number",
                                    "filter_op": "greater_than",
                                    "filter_value": 0,
                                },
                            }
                        ],
                    },
                },
            )

        assert column_id in str(exc_info.value.detail)

    @pytest.mark.parametrize("boundary", ["workspace", "organization"])
    def test_create_answers_outside_project_like_unknown_id(
        self, auth_client, user, project, custom_eval_config, boundary
    ):
        """A project id outside the caller's scope gets the unknown-id 400.

        The contract check resolves the id in the same scope as the create.
        """
        outside = make_outside_project(project, user, boundary)

        def answer_for(project_id):
            # The blank name keeps a second field error in every answer.
            response = auth_client.post(
                "/tracer/eval-task/",
                {
                    "project": project_id,
                    "name": "",
                    "run_type": "continuous",
                    "sampling_rate": 100,
                    "evals": [str(custom_eval_config.pk)],
                },
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            return response.content.decode().replace(project_id, "<id>")

        unknown = answer_for(str(uuid.uuid4()))
        assert "<id>" in unknown
        assert answer_for(str(outside.pk)) == unknown
        # The caller's own project resolves, so its answer differs.
        assert answer_for(str(project.pk)) != unknown

    @pytest.mark.parametrize("boundary", ["workspace", "organization"])
    def test_create_answers_outside_evaluator_like_unknown_id(
        self, auth_client, user, project, custom_eval_config, boundary
    ):
        """An evaluator id outside the caller's scope gets the unknown-id 400."""
        outside = make_custom_eval_config_for_project(
            make_outside_project(project, user, boundary),
            custom_eval_config,
            "Outside config",
        )

        def answer_for(config_id):
            # The blank name keeps a second field error in every answer.
            response = auth_client.post(
                "/tracer/eval-task/",
                {
                    "project": str(project.pk),
                    "name": "",
                    "run_type": "continuous",
                    "sampling_rate": 100,
                    "evals": [config_id],
                },
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            return response.content.decode().replace(config_id, "<id>")

        unknown = answer_for(str(uuid.uuid4()))
        assert "<id>" in unknown
        assert answer_for(str(outside.pk)) == unknown
        # The caller's own evaluator resolves, so its answer differs.
        assert answer_for(str(custom_eval_config.pk)) != unknown

    def test_serializer_without_view_resolves_no_project_or_evaluator(
        self, project, custom_eval_config
    ):
        """Outside the task view there is no caller scope, so no id resolves."""
        serializer = EvalTaskSerializer(
            data={
                "project": str(project.pk),
                "name": "Task without a view",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(custom_eval_config.pk)],
            }
        )

        assert not serializer.is_valid()
        assert set(serializer.errors) == {"project", "evals"}

    def test_create_eval_task_accepts_linked_source_id_filters(
        self, auth_client, populated_observe_project, eval_template
    ):
        """Trace drawer/Add Evals flows save direct source ids as task filters."""
        project = populated_observe_project["project"]
        trace = populated_observe_project["traces"][0]
        span = populated_observe_project["spans"][0]
        session = populated_observe_project["sessions"][0]
        config = CustomEvalConfig.objects.create(
            name="Linked source eval",
            project=project,
            eval_template=eval_template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )

        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Linked trace task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "row_type": "traces",
                "filters": {
                    "trace_id": [str(trace.id)],
                    "span_id": [span.id],
                    "session_id": [str(session.id)],
                },
                "evals": [str(config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task = EvalTask.objects.get(id=get_result(response)["id"])
        assert task.filters["project_id"] == str(project.id)
        assert task.filters["trace_id"] == [str(trace.id)]
        assert task.filters["span_id"] == [span.id]
        assert task.filters["session_id"] == [str(session.id)]

    def test_create_eval_task_rejects_invalid_linked_source_filter_shape(
        self, auth_client, project, custom_eval_config
    ):
        """Direct source id filters must be scalar strings or string lists."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Invalid linked trace task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "filters": {"trace_id": {"id": str(uuid.uuid4())}},
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_eval_task_accepts_and_canonicalizes_json_object_filter(
        self, auth_client, project, custom_eval_config
    ):
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Structured attribute task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "filters": {
                    "span_attributes_filters": [
                        {
                            "column_id": "customer.context",
                            "filter_config": {
                                "col_type": "SPAN_ATTRIBUTE",
                                "filter_type": "json",
                                "filter_op": "contains",
                                "filter_value": {"tier": "vip", "attempt": 2},
                            },
                        }
                    ]
                },
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        task = EvalTask.objects.get(id=get_result(response)["id"])
        saved_items = [
            *task.filters.get("filters", []),
            *task.filters.get("span_attributes_filters", []),
        ]
        saved = next(
            item for item in saved_items if item["column_id"] == "customer.context"
        )
        assert saved["filter_config"]["filter_type"] == "map"
        assert saved["filter_config"]["filter_value"] == {
            "attempt": 2,
            "tier": "vip",
        }

    @pytest.mark.parametrize(
        "filter_value",
        [
            {"nested": {"tier": "vip"}},
            {"nested": ["vip"]},
            {"nullable": None},
            {f"key-{index}": index for index in range(33)},
        ],
    )
    def test_create_eval_task_rejects_invalid_map_before_clickhouse(
        self,
        auth_client,
        project,
        custom_eval_config,
        filter_value,
    ):
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Invalid structured attribute task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "filters": {
                    "span_attributes_filters": [
                        {
                            "column_id": "customer.context",
                            "filter_config": {
                                "col_type": "SPAN_ATTRIBUTE",
                                "filter_type": "map",
                                "filter_op": "contains",
                                "filter_value": filter_value,
                            },
                        }
                    ]
                },
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        rendered = response.content.decode()
        assert "DB::Exception" not in rendered
        assert "ClickHouse" not in rendered


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskListAPI:
    """Tests for GET /tracer/eval-task/list_eval_tasks/ endpoint."""

    def test_list_eval_tasks_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/eval-task/list_eval_tasks/",
            {"project_id": str(project.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_list_eval_tasks_success(self, auth_client, project, eval_task):
        """List eval tasks for a project."""
        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks/",
            {"project_id": str(project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "metadata" in data or "table" in data

    def test_list_eval_tasks_empty(self, auth_client, project):
        """List returns empty when no eval tasks exist."""
        # Delete any existing eval tasks
        EvalTask.objects.filter(project=project).delete()

        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks/",
            {"project_id": str(project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_eval_tasks_rejects_legacy_query_aliases(self, auth_client, project):
        """List endpoint should expose only canonical query params."""
        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks/",
            {
                "projectId": str(project.id),
                "sortParams": json.dumps(
                    [{"column_id": "created_at", "direction": "desc"}]
                ),
                "pageNumber": "1",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskListWithProjectNameAPI:
    """Tests for GET /tracer/eval-task/list_eval_tasks_with_project_name/ endpoint."""

    def test_list_with_project_name_unauthenticated(self, api_client):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/"
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_list_with_project_name_success(self, auth_client, project, eval_task):
        """List eval tasks with project names."""
        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/",
            {
                "page_number": "0",
                "page_size": "25",
                "sort_params": json.dumps(
                    [{"column_id": "created_at", "direction": "desc"}]
                ),
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "metadata" in data or "table" in data

    def test_list_internal_error_is_sanitized(self, auth_client, project, monkeypatch):
        monkeypatch.setattr(EvalTaskView, "get_queryset", _raise_private_db_error)

        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/",
            {"page_number": "0", "page_size": "25"},
        )

        _assert_sanitized(
            response,
            "Evaluation tasks could not be loaded",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_list_with_project_name_rejects_grid_param_drift(
        self, auth_client, project
    ):
        """The frontend must send the backend serializer's canonical query shape."""
        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/",
            {
                "page": "1",
                "sort_by": "created_at",
                "sort_order": "desc",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["details"] == {
            "page": ["Unknown field."],
            "sort_by": ["Unknown field."],
            "sort_order": ["Unknown field."],
        }

    def test_list_with_project_name_rejects_legacy_filter_shape(
        self, auth_client, project
    ):
        """Filter query payload must use the canonical filter object."""
        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/",
            {
                "project_id": str(project.id),
                "filters": json.dumps(
                    [
                        {
                            "column_id": "name",
                            "filterConfig": {
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "Task",
                            },
                        }
                    ]
                ),
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_with_project_name_excludes_other_workspace_tasks(
        self, auth_client, project, user, eval_task, custom_eval_config
    ):
        """The org-level tasks route should still respect project workspace scope."""
        other_task = make_other_workspace_eval_task(project, user, custom_eval_config)

        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks_with_project_name/",
            {"page_number": "0", "page_size": "100"},
        )

        assert response.status_code == status.HTTP_200_OK
        rows = get_result(response)["table"]
        ids = {row["id"] for row in rows}
        assert str(eval_task.id) in ids
        assert str(other_task.id) not in ids


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskGetLogsAPI:
    """Tests for GET /tracer/eval-task/get_eval_task_logs/ endpoint."""

    def test_get_logs_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_logs_success(self, auth_client, eval_task):
        """Get logs for an eval task."""
        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "errors_count" in data or "success_count" in data

    def test_get_logs_counts_targets_apart_from_eval_runs(
        self, auth_client, eval_task, observation_span, custom_eval_config
    ):
        """One span run through two evals is two eval runs over one span."""
        second_config = make_custom_eval_config_for_project(
            eval_task.project, custom_eval_config, "Second Eval"
        )
        for config in (custom_eval_config, second_config):
            EvalLogger.objects.create(
                eval_task_id=str(eval_task.id),
                observation_span=observation_span,
                trace=observation_span.trace,
                custom_eval_config=config,
            )

        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["total_count"] == 2
        assert data["success_count"] == 2
        assert data["target_count"] == 1
        assert data["counts_sampled"] is False
        assert data["counts_row_limit"] == settings.EVAL_TASK_LOGS_COUNT_ROW_LIMIT

    def test_get_logs_continuous_counts_cover_newest_window_when_over_limit(
        self,
        auth_client,
        eval_task,
        observation_span,
        custom_eval_config,
        monkeypatch,
    ):
        monkeypatch.setattr(eval_task_views, "_EVAL_TASK_LOGS_COUNT_ROW_LIMIT", 3)
        make_logs_entries(
            eval_task,
            observation_span,
            custom_eval_config,
            [
                ERRORED_ENTRY,
                ERRORED_ENTRY,
                {"status": EvalEntryStatus.COMPLETED},
                WARNED_ENTRY,
                {"status": EvalEntryStatus.COMPLETED},
            ],
        )

        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["total_count"] == 3
        assert data["success_count"] == 3
        assert data["errors_count"] == 0
        assert data["error_groups"] == []
        assert data["warnings_count"] == 1
        assert data["counts_sampled"] is True
        assert data["counts_row_limit"] == 3

    def test_get_logs_continuous_window_tie_on_cutoff(
        self,
        auth_client,
        eval_task,
        observation_span,
        custom_eval_config,
        monkeypatch,
    ):
        monkeypatch.setattr(eval_task_views, "_EVAL_TASK_LOGS_COUNT_ROW_LIMIT", 3)
        now = timezone.now()
        tied_at = now - timedelta(minutes=2)
        make_logs_entries(
            eval_task,
            observation_span,
            custom_eval_config,
            [
                {"created_at": now - timedelta(minutes=4)},
                {"created_at": tied_at},
                {"created_at": tied_at},
                {"created_at": now - timedelta(minutes=1)},
                {"created_at": now},
            ],
        )
        ordered = list(
            EvalLogger.objects.filter(eval_task_id=str(eval_task.id))
            .order_by("-created_at", "-id")
            .values_list("id", "created_at")
        )
        assert ordered[2][1] == ordered[3][1] == tied_at
        # Everything outside the first three of the window order errors, so a
        # cutoff on ``created_at`` alone would count the tied fourth entry.
        EvalLogger.objects.filter(id__in=[row[0] for row in ordered[3:]]).update(
            **ERRORED_ENTRY
        )

        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["total_count"] == 3
        assert data["success_count"] == 3
        assert data["errors_count"] == 0
        assert data["counts_sampled"] is True

    def test_get_logs_continuous_exact_at_limit(
        self,
        auth_client,
        eval_task,
        observation_span,
        custom_eval_config,
        monkeypatch,
    ):
        monkeypatch.setattr(eval_task_views, "_EVAL_TASK_LOGS_COUNT_ROW_LIMIT", 3)
        make_logs_entries(
            eval_task,
            observation_span,
            custom_eval_config,
            [{"status": EvalEntryStatus.COMPLETED}] * 3,
        )

        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["total_count"] == 3
        assert data["counts_sampled"] is False

    def test_get_logs_historical_total_matches_progress_over_limit(
        self,
        auth_client,
        project,
        observation_span,
        custom_eval_config,
        monkeypatch,
    ):
        monkeypatch.setattr(eval_task_views, "_EVAL_TASK_LOGS_COUNT_ROW_LIMIT", 3)
        task = EvalTask.objects.create(
            project=project,
            name="Historical Logs Window Task",
            filters={},
            sampling_rate=1.0,
            run_type=RunType.HISTORICAL,
            status=EvalTaskStatus.COMPLETED,
            spans_limit=100,
        )
        task.evals.add(custom_eval_config)
        make_logs_entries(
            task,
            observation_span,
            custom_eval_config,
            [
                ERRORED_ENTRY,
                {"status": EvalEntryStatus.SKIPPED, "skipped_reason": "absent"},
                {"status": EvalEntryStatus.COMPLETED},
                WARNED_ENTRY,
                {"status": EvalEntryStatus.COMPLETED},
            ],
        )

        logs = get_result(
            auth_client.get(
                "/tracer/eval-task/get_eval_task_logs/",
                {"eval_task_id": str(task.id)},
            )
        )
        detail = auth_client.get(f"/tracer/eval-task/{task.id}/")
        listed = auth_client.get("/tracer/eval-task/", {"limit": 100})

        assert detail.status_code == status.HTTP_200_OK
        assert listed.status_code == status.HTTP_200_OK
        list_row = next(
            row for row in listed.json()["results"] if row["id"] == str(task.id)
        )
        assert logs["counts_sampled"] is False
        for progress in (get_result(detail)["progress"], list_row["progress"]):
            assert logs["total_count"] == progress["dispatched"] == 5
            assert (
                logs["success_count"] + logs["errors_count"] == (progress["completed"])
            )
            assert logs["skipped_count"] == progress["skipped"]

    def test_get_logs_caps_each_statement_and_other_views_do_not(
        self, auth_client, eval_task, monkeypatch
    ):
        recorded = []
        real_reads = eval_task_views.application_postgres_reads

        def recording_reads(**kwargs):
            recorded.append(kwargs)
            return real_reads(**kwargs)

        monkeypatch.setattr(
            eval_task_views, "application_postgres_reads", recording_reads
        )

        logs = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )

        assert logs.status_code == status.HTTP_200_OK
        assert recorded
        assert all(callable(kwargs["statement_timeout_ms"]) for kwargs in recorded)

        recorded.clear()
        listed = auth_client.get("/tracer/eval-task/", {"limit": 10})

        assert listed.status_code == status.HTTP_200_OK
        assert recorded
        assert all(kwargs["statement_timeout_ms"] is None for kwargs in recorded)

    def test_get_logs_statement_cancel_returns_503(
        self, auth_client, eval_task, monkeypatch
    ):
        real_aggregate = QuerySet.aggregate

        def cancelled_aggregate(queryset, *args, **kwargs):
            if queryset.model is EvalLogger:
                raise OperationalError("canceling statement due to statement timeout")
            return real_aggregate(queryset, *args, **kwargs)

        monkeypatch.setattr(QuerySet, "aggregate", cancelled_aggregate)
        recording_logger = _RecordingLogger()
        monkeypatch.setattr(eval_task_views, "logger", recording_logger)

        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(eval_task.id)},
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "eval_task_read_unavailable"
        unavailable = [
            kwargs
            for _level, event, kwargs in recording_logger.events
            if event == "eval_task.read_unavailable"
        ]
        assert unavailable == [
            {"action": "get_eval_task_logs", "error_type": "OperationalError"}
        ]

    def test_get_logs_rejects_other_workspace_task(
        self, auth_client, project, user, custom_eval_config
    ):
        """Task logs should not resolve same-org tasks from another workspace."""
        other_task = make_other_workspace_eval_task(project, user, custom_eval_config)

        response = auth_client.get(
            "/tracer/eval-task/get_eval_task_logs/",
            {"eval_task_id": str(other_task.id)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskPauseAPI:
    """Tests for POST /tracer/eval-task/pause_eval_task/ endpoint."""

    def test_pause_eval_task_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        # API expects eval_task_id as query param
        response = api_client.post(
            f"/tracer/eval-task/pause_eval_task/?eval_task_id={eval_task.id}",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_pause_eval_task_success(self, auth_client, eval_task):
        """Pause an eval task."""
        eval_task.status = EvalTaskStatus.RUNNING
        eval_task.save(update_fields=["status"])

        # API expects eval_task_id as query param, NOT body
        response = auth_client.post(
            f"/tracer/eval-task/pause_eval_task/?eval_task_id={eval_task.id}",
        )
        assert response.status_code == status.HTTP_200_OK

        eval_task.refresh_from_db()
        assert eval_task.status == EvalTaskStatus.PAUSED

    def test_pause_eval_task_not_found(self, auth_client):
        """Pause non-existent eval task fails."""
        fake_id = uuid.uuid4()
        response = auth_client.post(
            f"/tracer/eval-task/pause_eval_task/?eval_task_id={fake_id}",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskUnpauseAPI:
    """Tests for POST /tracer/eval-task/unpause_eval_task/ endpoint."""

    def test_unpause_eval_task_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        # API expects eval_task_id as query param
        response = api_client.post(
            f"/tracer/eval-task/unpause_eval_task/?eval_task_id={eval_task.id}",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_unpause_eval_task_success(self, auth_client, eval_task):
        """Unpause a paused eval task."""
        # First pause the task
        eval_task.status = EvalTaskStatus.PAUSED
        eval_task.save()

        # API expects eval_task_id as query param, NOT body
        response = auth_client.post(
            f"/tracer/eval-task/unpause_eval_task/?eval_task_id={eval_task.id}",
        )
        assert response.status_code == status.HTTP_200_OK

        eval_task.refresh_from_db()
        assert eval_task.status == EvalTaskStatus.PENDING

    def test_unpause_rejects_other_workspace_task(
        self, auth_client, project, user, custom_eval_config
    ):
        """The endpoint's scope, now shared with the AI tool through
        ``tracer.selectors.eval_tasks.scope``, still refuses a same-org task
        in another workspace."""
        other_task = make_other_workspace_eval_task(project, user, custom_eval_config)
        EvalTask.objects.filter(id=other_task.id).update(status=EvalTaskStatus.PAUSED)

        response = auth_client.post(
            f"/tracer/eval-task/unpause_eval_task/?eval_task_id={other_task.id}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_task.refresh_from_db()
        assert other_task.status == EvalTaskStatus.PAUSED

    def test_unpause_rejects_task_in_deleted_project(
        self, auth_client, project, eval_task
    ):
        eval_task.status = EvalTaskStatus.PAUSED
        eval_task.save()
        Project.all_objects.filter(id=project.id).update(deleted=True)

        response = auth_client.post(
            f"/tracer/eval-task/unpause_eval_task/?eval_task_id={eval_task.id}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        eval_task.refresh_from_db()
        assert eval_task.status == EvalTaskStatus.PAUSED


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskDeleteAPI:
    """Tests for POST /tracer/eval-task/mark_eval_tasks_deleted/ endpoint."""

    def test_delete_eval_tasks_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(eval_task.id)]},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_delete_eval_tasks_success(self, auth_client, eval_task):
        """Delete eval tasks."""
        # Body parameter
        response = auth_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(eval_task.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        eval_task.refresh_from_db()
        assert eval_task.status == EvalTaskStatus.DELETED

    def test_delete_multiple_eval_tasks(self, auth_client, project, custom_eval_config):
        """Delete multiple eval tasks."""
        # Create multiple eval tasks
        task1 = EvalTask.objects.create(
            project=project,
            name="Task 1",
            status=EvalTaskStatus.PENDING,
        )
        task2 = EvalTask.objects.create(
            project=project,
            name="Task 2",
            status=EvalTaskStatus.PENDING,
        )

        response = auth_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(task1.id), str(task2.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        task1.refresh_from_db()
        task2.refresh_from_db()
        assert task1.status == EvalTaskStatus.DELETED
        assert task2.status == EvalTaskStatus.DELETED

    def test_bulk_delete_cascades_soft_delete(
        self, auth_client, eval_task, trace, observation_span
    ):
        """Bulk delete soft-deletes each task's loggers and eval results."""
        task_logger = EvalTaskLogger.objects.create(
            eval_task=eval_task,
            status=EvalTaskStatus.PENDING,
        )
        eval_logger = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            eval_task_id=str(eval_task.id),
        )

        response = auth_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(eval_task.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        eval_task.refresh_from_db()
        assert eval_task.status == EvalTaskStatus.DELETED
        assert eval_task.deleted is True

        task_logger = EvalTaskLogger.all_objects.get(id=task_logger.id)
        assert task_logger.deleted is True
        assert task_logger.deleted_at is not None

        eval_logger = EvalLogger.all_objects.get(id=eval_logger.id)
        assert eval_logger.deleted is True
        assert eval_logger.deleted_at is not None

    def test_bulk_delete_leaves_other_tasks_results(
        self, auth_client, project, eval_task, trace, observation_span
    ):
        """Bulk-deleting one task must not touch another task's eval results."""
        other_task = EvalTask.objects.create(
            project=project,
            name="Other Task",
            status=EvalTaskStatus.PENDING,
        )
        other_logger = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            eval_task_id=str(other_task.id),
        )

        response = auth_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(eval_task.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        other_logger.refresh_from_db()
        assert other_logger.deleted is False

    def test_bulk_delete_leaves_another_organization_task_results(
        self, auth_client, user, project, eval_task, trace, observation_span
    ):
        """Ids from another organization in the same request change nothing."""
        other_org = Organization.objects.create(name="Other bulk delete org")
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other bulk delete workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_project = Project.no_workspace_objects.create(
            name="Other bulk delete project",
            organization=other_org,
            workspace=other_workspace,
            model_type=project.model_type,
            trace_type="observe",
        )
        other_task = EvalTask.no_workspace_objects.create(
            project=other_project,
            name="Other organization task",
            status=EvalTaskStatus.COMPLETED,
        )
        other_task_logger = EvalTaskLogger.objects.create(
            eval_task=other_task,
            status=EvalTaskStatus.COMPLETED,
        )
        # The result row is matched on its task id alone.
        other_result = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            eval_task_id=str(other_task.id),
        )
        own_result = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            eval_task_id=str(eval_task.id),
        )

        response = auth_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(eval_task.id), str(other_task.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        own_result = EvalLogger.all_objects.get(id=own_result.id)
        assert own_result.deleted is True

        other_task = EvalTask.all_objects.get(id=other_task.id)
        assert other_task.deleted is False
        assert other_task.status == EvalTaskStatus.COMPLETED
        other_task_logger = EvalTaskLogger.all_objects.get(id=other_task_logger.id)
        assert other_task_logger.deleted is False
        other_result = EvalLogger.all_objects.get(id=other_result.id)
        assert other_result.deleted is False
        assert other_result.deleted_at is None

    def test_bulk_delete_rejects_running_tasks(self, auth_client, project):
        """Running tasks cannot be bulk-deleted; they must be paused first."""
        running_task = EvalTask.objects.create(
            project=project,
            name="Running Task",
            status=EvalTaskStatus.RUNNING,
        )

        response = auth_client.post(
            "/tracer/eval-task/mark_eval_tasks_deleted/",
            {"eval_task_ids": [str(running_task.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        running_task.refresh_from_db()
        assert running_task.status == EvalTaskStatus.RUNNING
        assert running_task.deleted is False


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskDestroyAPI:
    """Tests for DELETE /tracer/eval-task/{id}/ (single REST delete)."""

    def test_destroy_eval_task_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        response = api_client.delete(f"/tracer/eval-task/{eval_task.id}/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_destroy_eval_task_cascades_soft_delete(
        self, auth_client, eval_task, trace, observation_span
    ):
        """DELETE on a single eval task soft-deletes its loggers and results."""
        task_logger = EvalTaskLogger.objects.create(
            eval_task=eval_task,
            status=EvalTaskStatus.PENDING,
        )
        eval_logger = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            eval_task_id=str(eval_task.id),
        )

        response = auth_client.delete(f"/tracer/eval-task/{eval_task.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT

        # The task itself is soft-deleted (filtered out of the default manager).
        assert not EvalTask.objects.filter(id=eval_task.id).exists()
        eval_task.refresh_from_db()
        assert eval_task.deleted is True
        assert eval_task.deleted_at is not None

        # Loggers and eval results cascade to soft-deleted (use all_objects
        # since the default manager hides deleted rows).
        task_logger = EvalTaskLogger.all_objects.get(id=task_logger.id)
        assert task_logger.deleted is True
        assert task_logger.deleted_at is not None

        eval_logger = EvalLogger.all_objects.get(id=eval_logger.id)
        assert eval_logger.deleted is True
        assert eval_logger.deleted_at is not None

    def test_destroy_eval_task_leaves_other_tasks_results(
        self, auth_client, project, eval_task, trace, observation_span
    ):
        """Deleting one task must not touch another task's eval results."""
        other_task = EvalTask.objects.create(
            project=project,
            name="Other Task",
            status=EvalTaskStatus.PENDING,
        )
        other_logger = EvalLogger.objects.create(
            trace=trace,
            observation_span=observation_span,
            eval_task_id=str(other_task.id),
        )

        response = auth_client.delete(f"/tracer/eval-task/{eval_task.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT

        other_logger.refresh_from_db()
        assert other_logger.deleted is False


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskUpdateAPI:
    """Tests for PATCH /tracer/eval-task/update_eval_task/ endpoint."""

    def test_update_eval_task_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        response = api_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "name": "Updated Name",
                "edit_type": "fresh_run",  # Required field
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_update_eval_task_success(self, auth_client, eval_task):
        """Update an eval task."""
        # Body parameter with required edit_type
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "name": "Updated Eval Task",
                "edit_type": "fresh_run",  # Required field
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_update_internal_error_is_sanitized(
        self, auth_client, eval_task, monkeypatch
    ):
        monkeypatch.setattr(
            EvalTaskView,
            "_scope_eval_task_queryset",
            _raise_private_db_error,
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "name": "Sanitized update",
                "edit_type": "fresh_run",
            },
            format="json",
        )

        _assert_sanitized(
            response,
            "Evaluation task could not be updated",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_update_eval_task_not_found(self, auth_client):
        """Update non-existent eval task fails."""
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(uuid.uuid4()),
                "name": "Test",
                "edit_type": "fresh_run",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_eval_task_rejects_other_project_eval_config(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """Task updates should not attach eval configs from another project."""
        other_project = Project.objects.create(
            name="Other Visible Eval Config Project For Update",
            organization=project.organization,
            workspace=project.workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_config = make_custom_eval_config_for_project(
            other_project, custom_eval_config, "Other Project Eval Config Update"
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "evals": [str(other_config.id)],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not eval_task.evals.filter(id=other_config.id).exists()

    def test_update_eval_task_rejects_other_project_filter_eval_metric(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """update_eval_task rejects a new EVAL_METRIC filter from another project."""
        other_project = make_sibling_project(project)
        other_config = make_custom_eval_config_for_project(
            other_project, custom_eval_config, "Other Project Filter Config Update"
        )

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "edit_type": "edit_rerun",
                "filters": {
                    "project_id": str(project.id),
                    "filters": [
                        {
                            "column_id": str(other_config.id),
                            "filter_config": {
                                "col_type": "EVAL_METRIC",
                                "filter_type": "number",
                                "filter_op": "greater_than",
                                "filter_value": 0,
                            },
                        }
                    ],
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert str(other_config.id) in response.content.decode()

    def test_update_eval_task_allows_resending_unchanged_stored_filters(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """update_eval_task allows resending stored filters whose eval was deleted."""
        deleted_config = make_custom_eval_config_for_project(
            project, custom_eval_config, "Deleted Filter Eval Config"
        )
        stored_filters = {
            "project_id": str(project.id),
            "filters": [
                {
                    "column_id": str(deleted_config.id),
                    "filter_config": {
                        "col_type": "EVAL_METRIC",
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0,
                    },
                }
            ],
        }
        eval_task.filters = stored_filters
        eval_task.save(update_fields=["filters"])
        deleted_config.delete()

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "edit_type": "edit_rerun",
                "filters": stored_filters,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    @pytest.mark.parametrize("boundary", ["workspace", "organization"])
    def test_update_eval_task_answers_outside_evaluator_like_unknown_id(
        self, auth_client, user, project, eval_task, custom_eval_config, boundary
    ):
        """An evaluator id outside the caller's scope gets the unknown-id 400.

        The contract check only requires a non-empty list; the view checks each
        id in the caller's scope and against the task's project.
        """
        outside = make_custom_eval_config_for_project(
            make_outside_project(project, user, boundary),
            custom_eval_config,
            "Outside config",
        )

        def answer_for(config_id):
            response = auth_client.patch(
                "/tracer/eval-task/update_eval_task/",
                {
                    "eval_task_id": str(eval_task.pk),
                    "evals": [config_id],
                    "edit_type": "edit_rerun",
                },
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            return response.content.decode().replace(config_id, "<id>")

        unknown = answer_for(str(uuid.uuid4()))
        assert "<id>" in unknown
        assert answer_for(str(outside.pk)) == unknown
        assert list(eval_task.evals.values_list("pk", flat=True)) == [
            custom_eval_config.pk
        ]

    def test_update_eval_task_rejects_empty_eval_list(self, auth_client, eval_task):
        """A task cannot be updated to have no eval configs."""
        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "evals": [],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_partial_update_rename_does_not_require_edit_type(
        self, auth_client, eval_task
    ):
        """Inline rename uses the detail PATCH route and should not rerun the task."""
        eval_task.status = EvalTaskStatus.COMPLETED
        eval_task.save(update_fields=["status"])

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.id}/",
            {"name": "Renamed Inline Task"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        eval_task.refresh_from_db()
        assert eval_task.name == "Renamed Inline Task"
        assert eval_task.status == EvalTaskStatus.COMPLETED

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_rename_answer_lists_only_workspace_evaluators(
        self,
        auth_client,
        user,
        project,
        eval_task,
        custom_eval_config,
        method,
    ):
        """A rename answers with the evaluators visible in the caller's workspace.

        A PATCH rename leaves the evaluators alone, so a linked evaluator from
        another workspace stays stored on the task. A PUT sends the evaluators
        the caller sees.
        """
        other_project = make_other_workspace_eval_task(
            project, user, custom_eval_config
        ).project
        other_config = make_custom_eval_config_for_project(
            other_project, custom_eval_config, "Other Workspace Linked Config"
        )
        eval_task.evals.add(other_config)
        links = EvalTask.evals.through.objects.filter(evaltask_id=eval_task.pk)
        stored = sorted(links.values_list("id", "customevalconfig_id"))
        assert {config_id for _, config_id in stored} == {
            custom_eval_config.pk,
            other_config.pk,
        }
        new_name = "Renamed With Linked Configs"
        data = {"name": new_name}
        if method == "put":
            data = full_detail_payload(eval_task, project, [custom_eval_config])
            data["name"] = new_name

        response = getattr(auth_client, method)(
            f"/tracer/eval-task/{eval_task.id}/", data, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert get_result(response)["evals"] == [str(custom_eval_config.pk)]
        eval_task.refresh_from_db()
        assert eval_task.name == new_name
        assert task_links_config(eval_task, custom_eval_config)
        if method == "patch":
            assert sorted(links.values_list("id", "customevalconfig_id")) == stored
        other_config.refresh_from_db()
        assert other_config.project_id == other_project.pk
        assert not other_config.deleted

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize("boundary", ["workspace", "organization"])
    def test_detail_edit_answers_outside_evaluator_like_unknown_id(
        self,
        auth_client,
        user,
        project,
        eval_task,
        custom_eval_config,
        method,
        boundary,
    ):
        """An evaluator id outside the caller's scope gets the unknown-id 400.

        PUT checks its body against the contract before the view loads the
        task. That check resolves ids in the same scope as the detail read.
        """
        outside = make_custom_eval_config_for_project(
            make_outside_project(project, user, boundary),
            custom_eval_config,
            "Outside config",
        )
        path = f"/tracer/eval-task/{eval_task.pk}/"

        def errors_for(config_id):
            # The blank name keeps a second field error in every answer.
            payload = {"name": "", "evals": [config_id]}
            if method == "put":
                payload.update(
                    project=str(project.pk),
                    run_type="continuous",
                    sampling_rate=100,
                )
            response = getattr(auth_client, method)(path, payload, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            return response.content.decode().replace(config_id, "<id>")

        unknown = errors_for(str(uuid.uuid4()))
        assert errors_for(str(outside.pk)) == unknown
        # An evaluator in the caller's scope resolves, so its answer differs.
        assert errors_for(str(custom_eval_config.pk)) != unknown
        assert list(eval_task.evals.values_list("pk", flat=True)) == [
            custom_eval_config.pk
        ]

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize("boundary", ["workspace", "organization"])
    def test_detail_edit_answers_outside_project_like_unknown_id(
        self,
        auth_client,
        user,
        project,
        eval_task,
        custom_eval_config,
        method,
        boundary,
    ):
        """A project id outside the caller's scope gets the unknown-id 400.

        PATCH answers from the edit's own serializer, which resolves ids in the
        caller's scope. PUT is answered by the contract check, which resolves
        them in the same scope.
        """
        outside = make_outside_project(project, user, boundary)
        path = f"/tracer/eval-task/{eval_task.pk}/"

        def errors_for(project_id):
            # The blank name keeps a second field error in every answer.
            payload = {"name": "", "project": project_id}
            if method == "put":
                payload.update(
                    evals=[str(custom_eval_config.pk)],
                    run_type="continuous",
                    sampling_rate=100,
                )
            response = getattr(auth_client, method)(path, payload, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            return response.content.decode().replace(project_id, "<id>")

        unknown = errors_for(str(uuid.uuid4()))
        assert "<id>" in unknown
        assert errors_for(str(outside.pk)) == unknown
        # A project in the caller's scope resolves, so its answer differs.
        assert errors_for(str(make_sibling_project(project).pk)) != unknown
        eval_task.refresh_from_db()
        assert eval_task.project_id == project.pk

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_detail_edit_past_the_evaluator_cap_saves_nothing(
        self, auth_client, project, eval_task, custom_eval_config, monkeypatch, method
    ):
        """An edit whose answer would list more evaluators than the cap is refused.

        The answer is read inside the edit's transaction, so the edit rolls back.
        """
        second = make_custom_eval_config_for_project(
            project, custom_eval_config, "Second linked config"
        )
        evals = [custom_eval_config, second]
        eval_task.evals.add(second)
        before = eval_task.name
        monkeypatch.setattr(
            eval_task_views, "_EVAL_TASK_LIST_COMPATIBILITY_RELATION_LIMIT", 1
        )
        data = {"name": "Renamed Past The Cap"}
        if method == "put":
            data = full_detail_payload(eval_task, project, evals)
            data["name"] = "Renamed Past The Cap"

        response = getattr(auth_client, method)(
            f"/tracer/eval-task/{eval_task.pk}/", data, format="json"
        )

        assert response.status_code == 422, response.content
        assert response.json()["code"] == "eval_task_response_too_large"
        eval_task.refresh_from_db()
        assert eval_task.name == before
        assert task_links_config(eval_task, custom_eval_config)
        assert task_links_config(eval_task, second)

    @pytest.mark.parametrize("method", ["put", "patch"])
    def test_detail_edit_accepts_evaluator_of_task_project(
        self, auth_client, project, eval_task, custom_eval_config, method
    ):
        added = make_custom_eval_config_for_project(
            project, custom_eval_config, "Second task project config"
        )
        evals = [custom_eval_config, added]
        data = {"evals": [str(config.pk) for config in evals]}
        if method == "put":
            data = full_detail_payload(eval_task, project, evals)

        response = getattr(auth_client, method)(
            f"/tracer/eval-task/{eval_task.pk}/", data, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_task.refresh_from_db()
        assert eval_task.project_id == project.pk
        assert task_links_config(eval_task, custom_eval_config)
        assert task_links_config(eval_task, added)

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize("matching", [False, True])
    def test_generic_update_checks_resulting_project(
        self, auth_client, project, eval_task, custom_eval_config, method, matching
    ):
        """Evaluators must belong to the project the task has after the edit."""
        sibling = make_sibling_project(project)
        config = make_custom_eval_config_for_project(
            sibling, custom_eval_config, "Sibling config"
        )
        data = {"evals": [str(config.pk)]}
        if method == "put":
            data = full_detail_payload(eval_task, project, [config])
        if matching:
            data["project"] = str(sibling.pk)

        response = getattr(auth_client, method)(
            f"/tracer/eval-task/{eval_task.pk}/", data, format="json"
        )

        assert response.status_code == (200 if matching else 400), response.content
        eval_task.refresh_from_db()
        assert eval_task.project_id == (sibling.pk if matching else project.pk)
        assert list(eval_task.evals.values_list("pk", flat=True)) == [
            config.pk if matching else custom_eval_config.pk
        ]

    def test_generic_project_only_patch_checks_retained_evals(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """Moving a task checks its live links against the new project."""
        sibling = make_sibling_project(project)

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {"project": str(sibling.pk)},
            format="json",
        )

        assert response.status_code == 400, response.content
        eval_task.refresh_from_db()
        assert eval_task.project_id == project.pk
        assert list(eval_task.evals.values_list("pk", flat=True)) == [
            custom_eval_config.pk
        ]

    def test_generic_project_patch_rejects_stored_filter_from_old_project(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """Moving a task rejects stored EVAL_METRIC filters from the old project."""
        sibling = make_sibling_project(project)
        sibling_config = make_custom_eval_config_for_project(
            sibling, custom_eval_config, "Sibling Move Eval Config"
        )
        eval_task.filters = {
            "project_id": str(project.id),
            "filters": [
                {
                    "column_id": str(custom_eval_config.id),
                    "filter_config": {
                        "col_type": "EVAL_METRIC",
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0,
                    },
                }
            ],
        }
        eval_task.save(update_fields=["filters"])

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {
                "project": str(sibling.pk),
                "evals": [str(sibling_config.pk)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert str(custom_eval_config.id) in response.content.decode()
        eval_task.refresh_from_db()
        assert eval_task.project_id == project.pk

    def test_generic_patch_allows_resending_stored_deleted_eval_filter(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """Detail PATCH keeping the project allows resending a deleted eval filter."""
        deleted_config = make_custom_eval_config_for_project(
            project, custom_eval_config, "Deleted Detail Patch Filter Config"
        )
        stored_filters = {
            "project_id": str(project.id),
            "filters": [
                {
                    "column_id": str(deleted_config.id),
                    "filter_config": {
                        "col_type": "EVAL_METRIC",
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0,
                    },
                }
            ],
        }
        eval_task.filters = stored_filters
        eval_task.save(update_fields=["filters"])
        deleted_config.delete()

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {"filters": stored_filters},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    @pytest.mark.parametrize("retained", ["soft_deleted", "sibling_project"])
    def test_generic_rename_keeps_retained_evals(
        self, auth_client, project, eval_task, custom_eval_config, retained
    ):
        """An edit that keeps the project and evaluators keeps every link."""
        sibling = make_sibling_project(project)
        owner = sibling if retained == "sibling_project" else project
        kept = make_custom_eval_config_for_project(
            owner, custom_eval_config, "Retained config"
        )
        eval_task.evals.add(kept)
        if retained == "soft_deleted":
            kept.delete()
        assert task_links_config(eval_task, kept)

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {"name": "Renamed With Retained Evals"},
            format="json",
        )

        assert response.status_code == 200, response.content
        eval_task.refresh_from_db()
        assert eval_task.name == "Renamed With Retained Evals"
        assert eval_task.project_id == project.pk
        assert task_links_config(eval_task, custom_eval_config)
        assert task_links_config(eval_task, kept)

    def test_generic_project_patch_ignores_soft_deleted_retained_evals(
        self, auth_client, project, eval_task, custom_eval_config
    ):
        """A soft-deleted link does not block moving the task."""
        sibling = make_sibling_project(project)
        moved = make_custom_eval_config_for_project(
            sibling, custom_eval_config, "Target project config"
        )
        eval_task.evals.set([moved, custom_eval_config])
        custom_eval_config.delete()
        assert task_links_config(eval_task, custom_eval_config)

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {"project": str(sibling.pk)},
            format="json",
        )

        assert response.status_code == 200, response.content
        eval_task.refresh_from_db()
        assert eval_task.project_id == sibling.pk
        assert task_links_config(eval_task, moved)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestEvalTaskDetailPatchRecoveryEligibility:
    """Generic PATCH preserves NULL activation; writable status is not acceptance."""

    @pytest.fixture
    def workflow_calls(self, monkeypatch):
        calls = {"described": [], "started": []}

        def describe(task_id):
            calls["described"].append(task_id)
            return workflow_client.WF_ABSENT

        def start(task, **kwargs):
            calls["started"].append((task.pk, kwargs))

        monkeypatch.setattr(
            workflow_client, "describe_eval_task_workflow_sync", describe
        )
        monkeypatch.setattr(workflow_client, "start_eval_task_workflow_sync", start)
        monkeypatch.setattr(eval_task_views, "start_eval_task_workflow_sync", start)
        return calls

    def _add_stale_backlog(self, task, custom_eval_config, trace):
        # PG-only, fixture-owned data: no CH seeding or global cleanup needed.
        span = ObservationSpan.objects.create(
            id=f"detail-patch-{uuid.uuid4().hex}",
            project=task.project,
            trace=trace,
            name="synthetic PATCH backlog",
            observation_type="llm",
        )
        entry = EvalLogger.objects.create(
            observation_span=span,
            trace=trace,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(task.pk),
            target_type=EvalTargetType.SPAN,
            status=EvalEntryStatus.RUNNING,
        )
        EvalLogger.all_objects.filter(pk=entry.pk).update(
            updated_at=task.created_at - timedelta(days=2)
        )

    def _snapshot(self, task):
        return (
            EvalTask.all_objects.using("default").filter(pk=task.pk).values().get(),
            list(
                EvalLogger.all_objects.using("default")
                .filter(eval_task_id=str(task.pk))
                .order_by("pk")
                .values()
            ),
            list(
                task.evals.using("default").order_by("pk").values_list("pk", flat=True)
            ),
        )

    def _assert_unstamped_and_unrecovered(self, task, expected, workflow_calls):
        assert self._snapshot(task) == expected
        task.refresh_from_db()
        assert task.start_time is None
        # Check the exact row as well as the real capped backlog/idle selector;
        # other tests' rows must not be deleted or hidden to make this pass.
        assert not (
            EvalTask.no_workspace_objects.using("default")
            .filter(automatic_recovery_eligibility(), pk=task.pk)
            .exists()
        )
        assert task.pk not in {
            candidate.pk for candidate in find_stranded_tasks(limit=1000)
        }
        outcome = recover_task(task, stale_running_seconds=7200)
        assert outcome["skipped"] and not outcome["restarted"], outcome
        assert (outcome["requeued"], outcome["failed"]) == (0, 0)
        assert workflow_calls == {"described": [], "started": []}
        assert self._snapshot(task) == expected

    @pytest.mark.parametrize("stored_last_run", ["before_creation", "at_creation"])
    @pytest.mark.parametrize("incoming_start_time", ["past", "future"])
    @pytest.mark.parametrize(
        "requested_status",
        [EvalTaskStatus.RUNNING, EvalTaskStatus.PAUSED, EvalTaskStatus.PENDING],
    )
    @pytest.mark.parametrize("incoming_last_run", ["past", "future"])
    @pytest.mark.parametrize("with_backlog", [False, True], ids=["idle", "backlog"])
    def test_detail_patch_cannot_activate_a_new_unstamped_continuous_task(
        self,
        auth_client,
        eval_task,
        custom_eval_config,
        trace,
        monkeypatch,
        workflow_calls,
        stored_last_run,
        incoming_start_time,
        requested_status,
        incoming_last_run,
        with_backlog,
    ):
        created = eval_task.created_at
        initial_last_run = (
            created - timedelta(seconds=1)
            if stored_last_run == "before_creation"
            else created
        )
        EvalTask.all_objects.filter(pk=eval_task.pk).update(last_run=initial_last_run)
        if with_backlog:
            self._add_stale_backlog(eval_task, custom_eval_config, trace)
        expected = self._snapshot(eval_task)
        assert (
            expected[0]["run_type"],
            expected[0]["status"],
            expected[0]["start_time"],
            expected[0]["continuous_cursor"],
        ) == (RunType.CONTINUOUS, EvalTaskStatus.PENDING, None, None)
        assert expected[0]["last_run"] <= created
        now = created + timedelta(seconds=10)
        monkeypatch.setattr(timezone, "now", lambda: now)
        supplied_start = created + timedelta(
            days=-1 if incoming_start_time == "past" else 1
        )
        supplied_last_run = created + timedelta(
            days=-1 if incoming_last_run == "past" else 1
        )

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {
                "start_time": supplied_start.isoformat(),
                "status": requested_status,
                "last_run": supplied_last_run.isoformat(),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        # Pin the landed writable fields, not new API ownership rules: a past
        # last_run persists; a future one is clamped to the locked stored value.
        # Neither it nor a client-written RUNNING status proves activation.
        expected[0].update(
            status=requested_status,
            last_run=(
                supplied_last_run if incoming_last_run == "past" else initial_last_run
            ),
            updated_at=now,
        )
        self._assert_unstamped_and_unrecovered(eval_task, expected, workflow_calls)

    @pytest.mark.parametrize("with_backlog", [False, True], ids=["idle", "backlog"])
    def test_detail_metadata_patch_leaves_legacy_running_task_unstamped(
        self,
        auth_client,
        eval_task,
        custom_eval_config,
        trace,
        monkeypatch,
        workflow_calls,
        with_backlog,
    ):
        now = timezone.now()
        old = now - timedelta(days=30)
        EvalTask.all_objects.filter(pk=eval_task.pk).update(
            status=EvalTaskStatus.RUNNING,
            created_at=old,
            last_run=old,
            start_time=None,
            continuous_cursor=None,
        )
        if with_backlog:
            self._add_stale_backlog(eval_task, custom_eval_config, trace)
        expected = self._snapshot(eval_task)
        monkeypatch.setattr(timezone, "now", lambda: now)

        response = auth_client.patch(
            f"/tracer/eval-task/{eval_task.pk}/",
            {"name": "renamed unstamped legacy task"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        expected[0].update(name="renamed unstamped legacy task", updated_at=now)
        self._assert_unstamped_and_unrecovered(eval_task, expected, workflow_calls)


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskGetDetailsAPI:
    """Tests for GET /tracer/eval-task/get_eval_details/ endpoint."""

    def test_get_details_unauthenticated(self, api_client, eval_task):
        """Unauthenticated requests should be rejected."""
        # NOTE: API uses 'eval_id', not 'eval_task_id'
        response = api_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(eval_task.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_details_ignores_extra_query_parameters(
        self, auth_client, eval_task, custom_eval_config
    ):
        """Cache-busting parameters must not turn a valid read into a 400."""
        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(eval_task.id), "_": "1731489000000", "v": "2"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["name"] == eval_task.name

    def test_get_details_still_rejects_a_non_uuid_eval_id(self, auth_client):
        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/", {"eval_id": "not-a-uuid"}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_details_success(self, auth_client, eval_task, custom_eval_config):
        """Get details for an eval task."""
        # NOTE: API uses 'eval_id', not 'eval_task_id'
        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(eval_task.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["name"] == eval_task.name

        from tracer.serializers.eval_task import EvalTaskDetailsResponseSerializer

        contract = EvalTaskDetailsResponseSerializer(data=response.json())
        assert contract.is_valid(), contract.errors
        assert "sampling_policy" in data
        assert "count" not in response.json() and "results" not in response.json()

    def test_get_details_internal_error_is_sanitized(
        self, auth_client, eval_task, monkeypatch
    ):
        monkeypatch.setattr(
            EvalTaskView,
            "_scope_eval_task_queryset",
            _raise_private_db_error,
        )

        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(eval_task.id)},
        )

        _assert_sanitized(
            response,
            "Evaluation task details could not be loaded",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_usage_internal_error_is_sanitized(
        self, auth_client, eval_task, monkeypatch
    ):
        monkeypatch.setattr(
            EvalTaskView,
            "_scope_eval_task_queryset",
            _raise_private_db_error,
        )

        response = auth_client.get(
            "/tracer/eval-task/get_usage/",
            {
                "eval_task_id": str(eval_task.id),
                "page": 1,
                "page_size": 25,
                "period": "30d",
            },
        )

        _assert_sanitized(
            response,
            "Evaluation task usage could not be loaded",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_usage_internal_value_error_is_sanitized(
        self, auth_client, eval_task, monkeypatch
    ):
        def raise_internal_value_error(*_args, **_kwargs):
            raise ValueError(_PRIVATE_DB_ERROR)

        monkeypatch.setattr(
            eval_task_views,
            "_compute_eval_aggregation",
            raise_internal_value_error,
        )

        response = auth_client.get(
            "/tracer/eval-task/get_usage/",
            {
                "eval_task_id": str(eval_task.id),
                "page": 1,
                "page_size": 25,
                "eval_aggregation": "true",
            },
        )

        _assert_sanitized(
            response,
            "Evaluation task usage could not be loaded",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_usage_invalid_aggregation_date_is_bad_request(
        self, auth_client, eval_task
    ):
        response = auth_client.get(
            "/tracer/eval-task/get_usage/",
            {
                "eval_task_id": str(eval_task.id),
                "page": 1,
                "page_size": 25,
                "eval_aggregation": "true",
                "start_date": "not-an-iso-date",
            },
        )

        _assert_sanitized(
            response,
            "start_date",
            status.HTTP_400_BAD_REQUEST,
        )

    def test_get_details_missing_task_returns_not_found(self, auth_client):
        """A missing eval task is a 404, not a retriable bad request."""
        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(uuid.uuid4())},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert get_result(response) == "Eval task not found"

    def test_get_details_rejects_other_workspace_task(
        self, auth_client, project, user, custom_eval_config
    ):
        """Task detail should not resolve same-org tasks from another workspace."""
        other_task = make_other_workspace_eval_task(project, user, custom_eval_config)

        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(other_task.id)},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestEvalTaskRowTypePersistence:
    """`row_type` round-trips through create / get / update (PR2).

    The FE sends one of `spans` / `traces` / `sessions` / `voiceCalls`; the
    backend persists it on EvalTask and surfaces it on every read so the
    UI's row-type tab survives an edit. Runtime semantics still spans-only
    until PR4.
    """

    @pytest.mark.parametrize("row_type", ["spans", "traces", "sessions", "voiceCalls"])
    def test_create_task_persists_row_type(
        self, auth_client, project, custom_eval_config, row_type
    ):
        """row_type round-trips through POST -> DB -> GET."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": f"Test {row_type} task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "row_type": row_type,
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        task_id = get_result(response)["id"]

        from tracer.models.eval_task import EvalTask

        task = EvalTask.objects.get(id=task_id)
        assert task.row_type == row_type

    def test_create_task_default_row_type_is_spans(
        self, auth_client, project, custom_eval_config
    ):
        """Omitting row_type defaults to 'spans' for back-compat."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": "Default row_type task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "evals": [str(custom_eval_config.id)],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        task_id = get_result(response)["id"]

        from tracer.models.eval_task import EvalTask

        task = EvalTask.objects.get(id=task_id)
        assert task.row_type == "spans"

    def test_live_session_task_is_listed_for_the_duplicate_check(
        self, auth_client, project, custom_eval_config
    ):
        """A session question's live task, created with the body the Ask page
        sends, lists with the fields its duplicate check matches on: name,
        run type, row type, evaluator names and the view's filters."""
        name = "Instant eval (live) · Did the user get help?"
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "name": name,
                "project": str(project.id),
                "evals": [str(custom_eval_config.id)],
                "filters": {},
                "run_type": "continuous",
                "row_type": "sessions",
                "sampling_rate": 100,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        task_id = get_result(response)["id"]
        task = EvalTask.objects.get(id=task_id)
        assert (task.run_type, task.row_type) == ("continuous", "sessions")

        response = auth_client.get(
            "/tracer/eval-task/list_eval_tasks/",
            {
                "project_id": str(project.id),
                "name": "Instant eval (live)",
                "page_number": 0,
                "page_size": 50,
            },
        )
        assert response.status_code == status.HTTP_200_OK
        table = get_result(response)["table"]
        rows = [row for row in table if str(row["id"]) == str(task_id)]
        assert len(rows) == 1
        row = rows[0]
        assert row["name"] == name
        assert row["run_type"] == "continuous"
        assert row["row_type"] == "sessions"
        assert row["evals_applied"] == [custom_eval_config.name]
        assert not (row["filters_applied"] or {}).get("filters")

    def test_get_eval_details_returns_row_type(
        self, auth_client, project, custom_eval_config
    ):
        """get_eval_details surfaces row_type so edit-mode hydration finds it."""
        from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType

        task = EvalTask.objects.create(
            project=project,
            name="Trace task",
            filters={},
            sampling_rate=100,
            run_type=RunType.CONTINUOUS,
            status=EvalTaskStatus.PENDING,
            spans_limit=100,
            row_type="traces",
        )
        task.evals.add(custom_eval_config)

        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/",
            {"eval_id": str(task.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["row_type"] == "traces"

    def test_get_eval_details_returns_weekly_spend_limit(
        self, auth_client, project, custom_eval_config
    ):
        """The task page hydrates the spend limit from get_eval_details."""
        from decimal import Decimal

        from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType

        def create_task(name: str, limit: Decimal | None) -> EvalTask:
            task = EvalTask.objects.create(
                project=project,
                name=name,
                filters={},
                sampling_rate=100,
                run_type=RunType.CONTINUOUS,
                status=EvalTaskStatus.PENDING,
                weekly_spend_limit_usd=limit,
            )
            task.evals.add(custom_eval_config)
            return task

        capped = create_task("Capped task", Decimal("5"))
        uncapped = create_task("Uncapped task", None)

        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/", {"eval_id": str(capped.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["weekly_spend_limit_usd"] == "5"

        response = auth_client.get(
            "/tracer/eval-task/get_eval_details/", {"eval_id": str(uncapped.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "weekly_spend_limit_usd" in result
        assert result["weekly_spend_limit_usd"] is None

    def test_update_eval_task_rejects_row_type_change(self, auth_client, eval_task):
        """row_type is immutable after task creation.

        Pins the API contract: clients can't change row_type on an
        existing task. The dispatcher / target_type wiring / dedup
        index all depend on row_type being stable for the task's
        lifetime, so the endpoint rejects any explicit row_type in
        an update request (matching or not).
        """
        original_row_type = eval_task.row_type
        assert original_row_type == "spans"

        response = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "row_type": "sessions",
                "edit_type": "fresh_run",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        eval_task.refresh_from_db()
        assert eval_task.row_type == original_row_type


def _live_session_body(project, config, **extra):
    """The body Keep answering posts for a session question."""
    return {
        "name": "Instant eval (live) · Did the user get help?",
        "project": str(project.id),
        "evals": [str(config.id)],
        "filters": {},
        "run_type": "continuous",
        "row_type": "sessions",
        "sampling_rate": 100,
        **extra,
    }


def _live_session_tasks(project):
    return EvalTask.objects.filter(
        project=project, run_type="continuous", row_type="sessions"
    )


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_is_reused_only_when_asked(
    auth_client, project, custom_eval_config
):
    """A start that asks for reuse gets the matching live task back; the task
    editor, which doesn't ask, still saves the task it was told to."""
    body = _live_session_body(project, custom_eval_config, reuse_existing=True)
    first = auth_client.post("/tracer/eval-task/", body, format="json")
    again = auth_client.post("/tracer/eval-task/", body, format="json")
    assert (first.status_code, again.status_code) == (200, 200)
    assert get_result(again)["id"] == get_result(first)["id"]
    assert _live_session_tasks(project).count() == 1

    editor = auth_client.post(
        "/tracer/eval-task/",
        _live_session_body(project, custom_eval_config),
        format="json",
    )
    assert editor.status_code == status.HTTP_200_OK
    assert get_result(editor)["id"] != get_result(first)["id"]
    assert _live_session_tasks(project).count() == 2


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_is_not_handed_another_views_task(
    auth_client, project, custom_eval_config
):
    """Reuse matches the view's filters too: once the saved task's view
    filters differ from the start's, the start saves its own task."""
    body = _live_session_body(project, custom_eval_config, reuse_existing=True)
    first = auth_client.post("/tracer/eval-task/", body, format="json")
    again = auth_client.post("/tracer/eval-task/", body, format="json")
    assert (first.status_code, again.status_code) == (200, 200)
    assert get_result(again)["id"] == get_result(first)["id"]

    saved = EvalTask.objects.get(id=get_result(first)["id"])
    user_filter = {
        "column_id": "user_id",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "alice@example.com",
        },
    }
    EvalTask.objects.filter(id=saved.id).update(
        filters={**(saved.filters or {}), "filters": [user_filter]}
    )

    other = auth_client.post("/tracer/eval-task/", body, format="json")
    assert other.status_code == status.HTTP_200_OK
    assert get_result(other)["id"] != get_result(first)["id"]
    assert _live_session_tasks(project).count() == 2


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
def test_concurrent_live_session_starts_save_and_start_one_task(
    user, organization, workspace, project, custom_eval_config, monkeypatch
):
    """Two Keep answering starts at once, both past validation before either
    saves, save one task, start its workflow once and return its id to both."""
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent row-lock behavior requires PostgreSQL")
    login = APIClient().post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123", "remember_me": True},
        format="json",
    )
    assert login.status_code == 200
    token = login.data["access"]
    body = _live_session_body(project, custom_eval_config, reuse_existing=True)
    barrier = Barrier(2)
    guard = Lock()
    starts = []
    check_evals = EvalTaskView._invalid_eval_ids_for_project

    def both_validated(self, eval_ids, project_id):
        # Runs before the create transaction: neither request saves until both
        # have got this far.
        barrier.wait(timeout=15)
        return check_evals(self, eval_ids, project_id)

    def start(task):
        with guard:
            starts.append(str(task.id))

    monkeypatch.setattr(EvalTaskView, "_invalid_eval_ids_for_project", both_validated)
    monkeypatch.setattr(eval_task_views, "start_eval_task_workflow_sync", start)

    def request():
        close_old_connections()
        try:
            client = APIClient()
            client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {token}",
                HTTP_X_ORGANIZATION_ID=str(organization.id),
                HTTP_X_WORKSPACE_ID=str(workspace.id),
            )
            response = client.post("/tracer/eval-task/", body, format="json")
            return response.status_code, get_result(response)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: request(), range(2)))
    assert [code for code, _ in responses] == [200, 200], responses
    task = _live_session_tasks(project).get()
    assert {str(result["id"]) for _, result in responses} == {str(task.id)}
    assert starts == [str(task.id)]


def _session_reuse_post(client, project, config, **extra):
    return client.post(
        "/tracer/eval-task/",
        _live_session_body(project, config, reuse_existing=True, **extra),
        format="json",
    )


def _flag_filter(value):
    """A span attribute map filter on one member, ``enabled``."""
    return {
        "filters": [
            {
                "column_id": "routing",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "map",
                    "filter_op": "contains",
                    "filter_value": {"enabled": value},
                },
            }
        ]
    }


def _user_id_filter(values):
    return {
        "filters": [
            {
                "column_id": "user_id",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": values,
                },
            }
        ]
    }


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_hands_back_a_paused_task_with_its_status(
    auth_client, project, custom_eval_config
):
    """A paused task over the same view, saved under another name, is handed
    back with its status: not saved again, and not resumed."""
    paused = EvalTask.objects.create(
        project=project,
        name="Weekly help check",
        filters={"project_id": str(project.id)},
        sampling_rate=100,
        run_type="continuous",
        row_type="sessions",
        status=EvalTaskStatus.PAUSED,
    )
    paused.evals.add(custom_eval_config)

    response = _session_reuse_post(auth_client, project, custom_eval_config)

    assert response.status_code == status.HTTP_200_OK
    assert get_result(response) == {"id": str(paused.id), "matched_status": "paused"}
    paused.refresh_from_db()
    assert paused.status == EvalTaskStatus.PAUSED
    assert _live_session_tasks(project).count() == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("live_status", ["running", "pending"])
def test_live_session_start_prefers_an_answering_task_to_an_older_paused_one(
    auth_client, project, custom_eval_config, live_status
):
    """An older paused task and a newer one still answering, over the same
    view: a start gets the one answering back, and the paused one is left as
    it is."""
    paused = EvalTask.objects.create(
        project=project,
        name="Weekly help check",
        filters={"project_id": str(project.id)},
        sampling_rate=100,
        run_type="continuous",
        row_type="sessions",
        status=EvalTaskStatus.PAUSED,
    )
    paused.evals.add(custom_eval_config)
    live = EvalTask.objects.create(
        project=project,
        name="Instant eval (live) · Did the user get help?",
        filters={"project_id": str(project.id)},
        sampling_rate=100,
        run_type="continuous",
        row_type="sessions",
        status=live_status,
    )
    live.evals.add(custom_eval_config)
    # The paused task is the older one, whatever order their ids fall in.
    EvalTask.objects.filter(id=paused.id).update(
        created_at=live.created_at - timedelta(hours=1)
    )

    response = _session_reuse_post(auth_client, project, custom_eval_config)

    assert response.status_code == status.HTTP_200_OK
    assert get_result(response) == {"id": str(live.id), "matched_status": live_status}
    paused.refresh_from_db()
    assert paused.status == EvalTaskStatus.PAUSED
    assert _live_session_tasks(project).count() == 2


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_gets_its_task_back_after_an_editor_save(
    auth_client, project, custom_eval_config
):
    """The task editor saves its window and preset with a live task. A live
    task doesn't read them, so a later start still gets that task back; a
    real restriction saved beside them still keeps the tasks apart."""
    first = _session_reuse_post(auth_client, project, custom_eval_config)
    assert first.status_code == status.HTTP_200_OK
    saved_id = get_result(first)["id"]
    edited = {
        "project_id": str(project.id),
        "date_range": ["2026-11-01T00:00:00Z", "2026-11-08T00:00:00Z"],
        "date_preset": "7d",
        "filters": [],
    }
    EvalTask.objects.filter(id=saved_id).update(filters=edited)

    again = _session_reuse_post(auth_client, project, custom_eval_config)

    assert again.status_code == status.HTTP_200_OK
    assert get_result(again)["id"] == saved_id
    assert _live_session_tasks(project).count() == 1

    one_session = {**edited, "session_id": [str(uuid.uuid4())]}
    EvalTask.objects.filter(id=saved_id).update(filters=one_session)
    other = _session_reuse_post(auth_client, project, custom_eval_config)
    assert other.status_code == status.HTTP_200_OK
    assert get_result(other)["id"] != saved_id
    assert _live_session_tasks(project).count() == 2


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_tells_true_from_one_in_a_filter(
    auth_client, project, custom_eval_config
):
    """A map filter on ``true`` and one on ``1`` select different sessions, so
    a start over one is never handed the other's task."""
    flagged = _session_reuse_post(
        auth_client, project, custom_eval_config, filters=_flag_filter(True)
    )
    again = _session_reuse_post(
        auth_client, project, custom_eval_config, filters=_flag_filter(True)
    )
    assert (flagged.status_code, again.status_code) == (200, 200)
    assert get_result(again)["id"] == get_result(flagged)["id"]

    numbered = _session_reuse_post(
        auth_client, project, custom_eval_config, filters=_flag_filter(1)
    )

    assert numbered.status_code == status.HTTP_200_OK
    assert get_result(numbered)["id"] != get_result(flagged)["id"]
    assert _live_session_tasks(project).count() == 2


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_refuses_a_user_filter_that_names_no_user(
    auth_client, project, custom_eval_config
):
    """A User ID filter that must match a user but names none would answer
    every session; it is refused rather than saved."""
    named = _session_reuse_post(
        auth_client,
        project,
        custom_eval_config,
        filters=_user_id_filter(["alice@example.com"]),
    )
    assert named.status_code == status.HTTP_200_OK

    nobody = _session_reuse_post(
        auth_client, project, custom_eval_config, filters=_user_id_filter([""])
    )

    assert nobody.status_code == status.HTTP_400_BAD_REQUEST
    assert _live_session_tasks(project).count() == 1


@pytest.mark.integration
@pytest.mark.api
def test_task_edit_refuses_a_user_filter_that_names_no_user(auth_client, eval_task):
    """The task editor can't save such a filter either; the task keeps the
    filters it had."""

    def edit(filters):
        return auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(eval_task.id),
                "filters": filters,
                "edit_type": "fresh_run",
            },
            format="json",
        )

    named = edit(_user_id_filter(["alice@example.com"]))
    assert named.status_code == status.HTTP_200_OK
    eval_task.refresh_from_db()
    saved = eval_task.filters

    nobody = edit(_user_id_filter([""]))

    assert nobody.status_code == status.HTTP_400_BAD_REQUEST
    eval_task.refresh_from_db()
    assert eval_task.filters == saved


@pytest.mark.integration
@pytest.mark.api
def test_live_session_start_is_refused_once_the_project_leaves_the_workspace(
    auth_client, user, project, custom_eval_config, monkeypatch
):
    """The project moves to another workspace after the request was checked
    and before the start locks it: the start is refused, and no existing
    task id is handed back."""
    first = _session_reuse_post(auth_client, project, custom_eval_config)
    assert first.status_code == status.HTTP_200_OK
    saved_id = str(get_result(first)["id"])
    elsewhere = Workspace.objects.create(
        name="Elsewhere",
        organization=project.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    check_evals = EvalTaskView._invalid_eval_ids_for_project

    def moved_after_checks(self, eval_ids, project_id):
        invalid = check_evals(self, eval_ids, project_id)
        Project._base_manager.filter(id=project.id).update(workspace=elsewhere)
        return invalid

    monkeypatch.setattr(
        EvalTaskView, "_invalid_eval_ids_for_project", moved_after_checks
    )

    again = _session_reuse_post(auth_client, project, custom_eval_config)

    assert again.status_code == status.HTTP_400_BAD_REQUEST
    assert saved_id not in again.content.decode()
    assert _live_session_tasks(project).count() == 1


@pytest.mark.integration
@pytest.mark.api
def test_live_session_reuse_reads_only_tasks_with_its_evaluators_and_sampling(
    auth_client, project, custom_eval_config
):
    """Reuse narrows its candidates in the database: tasks with other
    evaluators or another sampling rate are never read into the request."""
    other_config = make_custom_eval_config_for_project(
        project, custom_eval_config, "Other question"
    )
    unrelated = []
    for evals, sampling_rate in (
        ([other_config], 100),
        ([custom_eval_config], 50),
        ([custom_eval_config, other_config], 100),
    ):
        task = EvalTask.objects.create(
            project=project,
            name="Instant eval (live) · Other question",
            filters={"project_id": str(project.id)},
            sampling_rate=sampling_rate,
            run_type="continuous",
            row_type="sessions",
            status=EvalTaskStatus.RUNNING,
        )
        task.evals.add(*evals)
        unrelated.append(task)
    first = _session_reuse_post(auth_client, project, custom_eval_config)
    assert first.status_code == status.HTTP_200_OK

    with CaptureQueriesContext(connections["default"]) as captured:
        again = _session_reuse_post(auth_client, project, custom_eval_config)

    assert get_result(again)["id"] == get_result(first)["id"]
    statements = "\n".join(query["sql"] for query in captured.captured_queries)
    for task in unrelated:
        assert str(task.id) not in statements
        assert task.id.hex not in statements


@pytest.mark.integration
@pytest.mark.api
class TestCompositeEvalAcrossRowTypes:
    """Composite eval templates are now valid on every row_type (TH-5158).

    Earlier the runtime raised ``NotImplementedError`` for composite + non-span
    row_type; the API layer never blocked it, so these tests pin the new
    behaviour: composite + traces / sessions creates a task cleanly.
    """

    @pytest.fixture
    def composite_custom_eval_config(self, db, project, organization, workspace):
        from model_hub.models.evals_metric import (
            CompositeEvalChild,
            EvalTemplate,
        )
        from tracer.models.custom_eval_config import CustomEvalConfig

        parent = EvalTemplate.objects.create(
            name="Composite (api test)",
            description="composite parent",
            organization=organization,
            workspace=workspace,
            template_type="composite",
            aggregation_enabled=True,
            aggregation_function="weighted_avg",
            pass_threshold=0.5,
            config={"type": "composite"},
        )
        child = EvalTemplate.objects.create(
            name="Child (api test)",
            description="composite child",
            organization=organization,
            workspace=workspace,
            template_type="single",
            config={"type": "pass_fail", "criteria": "ok"},
            pass_threshold=0.5,
        )
        CompositeEvalChild.objects.create(
            parent=parent, child=child, order=0, weight=1.0
        )
        return CustomEvalConfig.objects.create(
            name="Composite custom config",
            project=project,
            eval_template=parent,
            config={"threshold": 0.5},
            mapping={"input": "input", "output": "output"},
            filters={},
        )

    @pytest.mark.parametrize("row_type", ["traces", "sessions"])
    def test_composite_template_now_allowed_for_row_type(
        self, auth_client, project, composite_custom_eval_config, row_type
    ):
        """Creating a composite-eval task with row_type=traces|sessions succeeds."""
        response = auth_client.post(
            "/tracer/eval-task/",
            {
                "project": str(project.id),
                "name": f"composite {row_type} task",
                "run_type": "continuous",
                "sampling_rate": 100,
                "row_type": row_type,
                "evals": [str(composite_custom_eval_config.id)],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        task_id = get_result(response)["id"]
        task = EvalTask.objects.get(id=task_id)
        assert task.row_type == row_type
        assert task.evals.filter(id=composite_custom_eval_config.id).exists()


def test_eval_metric_filter_ids_extracts_ordered_unique_ids():
    """eval_metric_filter_ids handles camelCase, snake_case, duplicates, and junk."""
    rows = [
        "not-a-dict",
        {"column_id": "ignored", "filter_config": "not-a-dict"},
        {
            "column_id": "eval-1",
            "filter_config": {"col_type": "EVAL_METRIC"},
        },
        {
            "columnId": "eval-2",
            "filterConfig": {"colType": "eval_metric"},
        },
        {
            "column_id": "eval-1",
            "filter_config": {"col_type": "EVAL_METRIC"},
        },
        {
            "column_id": "tag-1",
            "filter_config": {"col_type": "TAG"},
        },
    ]

    assert eval_metric_filter_ids(rows) == ("eval-1", "eval-2")


@pytest.mark.integration
@pytest.mark.api
class TestUpdateEvalTaskConfigUpdates:
    """Tests for eval_config_updates handled atomically in update_eval_task."""

    def _make_task(self, project, config, *, task_status=EvalTaskStatus.PAUSED):
        task = EvalTask.objects.create(
            project=project,
            name=f"Task {uuid.uuid4().hex[:6]}",
            run_type=RunType.CONTINUOUS,
            sampling_rate=100,
            status=task_status,
            continuous_cursor=timezone.now() - timedelta(hours=1),
            start_time=timezone.now() - timedelta(days=1),
            filters={"filters": []},
        )
        task.evals.add(config)
        return task

    def test_running_task_rejects_eval_config_updates(
        self, auth_client, project, custom_eval_config
    ):
        original_mapping = dict(custom_eval_config.mapping or {})
        task = self._make_task(
            project, custom_eval_config, task_status=EvalTaskStatus.RUNNING
        )
        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "mapping": {"input": "output.value"},
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "pause it first" in str(get_result(resp))
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping

    def test_paused_continuous_task_updates_config_and_resets_cursor(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        monkeypatch.setattr(
            eval_task_views, "start_eval_task_workflow_sync", lambda *a, **kw: None
        )
        task = self._make_task(project, custom_eval_config)
        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "mapping": {"input": "output.value"},
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.mapping == {"input": "output.value"}
        assert task.continuous_cursor is None
        assert task.start_time == task.last_run

    def test_shared_config_refused_with_no_partial_write(
        self, auth_client, project, custom_eval_config
    ):
        original_mapping = dict(custom_eval_config.mapping or {})
        task_a = self._make_task(project, custom_eval_config)
        self._make_task(project, custom_eval_config)
        original_name = task_a.name

        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task_a.id),
                "name": "Should Roll Back",
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "mapping": {"input": "output.value"},
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "different name" in str(get_result(resp))
        custom_eval_config.refresh_from_db()
        task_a.refresh_from_db()
        assert custom_eval_config.mapping == original_mapping
        assert task_a.name == original_name

    def test_unchanged_resend_on_shared_config_is_allowed(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        monkeypatch.setattr(
            eval_task_views, "start_eval_task_workflow_sync", lambda *a, **kw: None
        )
        task_a = self._make_task(project, custom_eval_config)
        self._make_task(project, custom_eval_config)
        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task_a.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "name": custom_eval_config.name,
                        "mapping": custom_eval_config.mapping or {},
                        "config": custom_eval_config.config or {},
                        "model": custom_eval_config.model,
                        "error_localizer": custom_eval_config.error_localizer,
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK

    def test_eval_edit_plus_filters_change_requires_fresh_run(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        monkeypatch.setattr(
            eval_task_views, "start_eval_task_workflow_sync", lambda *a, **kw: None
        )
        task = self._make_task(project, custom_eval_config)
        new_filters = {
            "filters": [
                {
                    "column_id": "model",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4o",
                    },
                }
            ]
        }
        payload = {
            "eval_task_id": str(task.id),
            "evals": [str(custom_eval_config.id)],
            "filters": new_filters,
            "eval_config_updates": [
                {
                    "id": str(custom_eval_config.id),
                    "mapping": {"input": "output.value"},
                }
            ],
            "edit_type": "edit_rerun",
        }
        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/", payload, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        payload["edit_type"] = "fresh_run"
        resp_fresh = auth_client.patch(
            "/tracer/eval-task/update_eval_task/", payload, format="json"
        )
        assert resp_fresh.status_code == status.HTTP_200_OK

    def test_rename_only_persists_name_without_evals_changed(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        monkeypatch.setattr(
            eval_task_views, "start_eval_task_workflow_sync", lambda *a, **kw: None
        )
        task = self._make_task(project, custom_eval_config)
        original_cursor = task.continuous_cursor

        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "name": "Renamed Eval Only",
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.name == "Renamed Eval Only"
        assert task.continuous_cursor == original_cursor

    def test_update_id_not_in_evals_and_duplicate_name_refused(
        self, auth_client, project, custom_eval_config
    ):
        other = make_custom_eval_config_for_project(
            project, custom_eval_config, "Existing Sibling Eval"
        )
        task = self._make_task(project, custom_eval_config)

        resp_missing = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {"id": str(other.id), "name": "New Name"},
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp_missing.status_code == status.HTTP_400_BAD_REQUEST

        resp_dup = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "name": "Task Should Not Change",
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "name": other.name,
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp_dup.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists in this project" in str(get_result(resp_dup))
        task.refresh_from_db()
        assert task.name != "Task Should Not Change"

    def test_eval_template_change_counts_as_evals_changed(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        from model_hub.models.evals_metric import EvalTemplate

        monkeypatch.setattr(
            eval_task_views, "start_eval_task_workflow_sync", lambda *a, **kw: None
        )
        alt_template = EvalTemplate.objects.create(
            name=f"alt_template_{uuid.uuid4().hex[:6]}",
            organization=project.organization,
            workspace=project.workspace,
            config={},
        )
        task = self._make_task(project, custom_eval_config)

        resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "eval_template": str(alt_template.id),
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.eval_template_id == alt_template.id
        assert task.continuous_cursor is None

    def test_pinned_version_set_and_clear_persist_and_trigger_change_detection(
        self, auth_client, project, custom_eval_config, monkeypatch
    ):
        from model_hub.models.evals_metric import EvalTemplateVersion
        from tracer.services.eval_tasks.config_hash import resolved_config_hash

        monkeypatch.setattr(
            eval_task_views, "start_eval_task_workflow_sync", lambda *a, **kw: None
        )
        v1 = EvalTemplateVersion.objects.create(
            eval_template=custom_eval_config.eval_template,
            version_number=1,
            organization=project.organization,
            workspace=project.workspace,
            criteria="Version 1 criteria",
            model="gpt-4o",
        )
        EvalTemplateVersion.objects.create(
            eval_template=custom_eval_config.eval_template,
            version_number=2,
            is_default=True,
            organization=project.organization,
            workspace=project.workspace,
            criteria="Version 2 default criteria",
            model="gpt-4.1",
        )
        task = self._make_task(project, custom_eval_config)
        initial_hash = resolved_config_hash(custom_eval_config)

        pin_resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "pinned_version": str(v1.id),
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert pin_resp.status_code == status.HTTP_200_OK, pin_resp.content
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.pinned_version_id == v1.id
        pinned_hash = resolved_config_hash(custom_eval_config)
        assert pinned_hash != initial_hash
        assert task.continuous_cursor is None

        # Restore cursor and clear the pin back to default via version-only edit.
        EvalTask.objects.filter(id=task.id).update(
            status=EvalTaskStatus.PAUSED,
            continuous_cursor=timezone.now() - timedelta(minutes=30),
        )
        clear_resp = auth_client.patch(
            "/tracer/eval-task/update_eval_task/",
            {
                "eval_task_id": str(task.id),
                "evals": [str(custom_eval_config.id)],
                "eval_config_updates": [
                    {
                        "id": str(custom_eval_config.id),
                        "pinned_version": None,
                    }
                ],
                "edit_type": "edit_rerun",
            },
            format="json",
        )
        assert clear_resp.status_code == status.HTTP_200_OK, clear_resp.content
        custom_eval_config.refresh_from_db()
        task.refresh_from_db()
        assert custom_eval_config.pinned_version_id is None
        assert resolved_config_hash(custom_eval_config) == initial_hash
        assert resolved_config_hash(custom_eval_config) != pinned_hash
        assert task.continuous_cursor is None
