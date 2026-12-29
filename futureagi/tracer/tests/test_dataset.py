import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from redis.exceptions import RedisError
from rest_framework import status
from rest_framework.views import APIView
from temporalio.exceptions import ApplicationError

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    QueueItemSourceType,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.score import Score
from model_hub.utils.dataset_limit import DatasetLimitCheck, DatasetLimitOutcome
from tfc.constants.api_calls import APICallTypeChoices
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.error_codes import get_error_message
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
)

DATASET_LIMIT_ALLOWED = DatasetLimitCheck(DatasetLimitOutcome.ALLOWED)

# Span content that cannot be read exactly: a retryable hydration refusal, a
# refusal that will not change, and content that is gone. Only the first is
# answered with Retry-After.
TRAJECTORY_REFUSALS = pytest.mark.parametrize(
    ("code", "retry_after"),
    [
        ("items_not_yet_visible", "5"),
        ("logical_content_unavailable", None),
        (None, None),
    ],
    ids=["not-yet-visible", "refused", "content-gone"],
)


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


def get_result_rows(response):
    result = get_result(response)
    if isinstance(result, dict) and "results" in result:
        return result["results"]
    return result


def trajectory_refusal(code):
    """The trajectory read error for ``code``; None is content that is gone."""
    if code is None:
        return TrajectoryContentUnavailable(surface="dataset")
    return TrajectoryHydrationUnavailable(code)


def assert_typed_trajectory_503(response, retry_after):
    """The global handler's answer: 503, Retry-After only when retrying can
    help, and never the raw error code."""
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.headers.get("Retry-After") == retry_after
    body = response.json()
    assert body["code"] == (
        "service_unavailable" if retry_after else "trace_content_unsupported"
    )
    assert "items_not_yet_visible" not in str(body)
    assert "logical_content_unavailable" not in str(body)


@pytest.fixture
def other_workspace(db, organization, user):
    """Create a same-organization workspace outside the active request scope."""
    return Workspace.objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def other_organization(db):
    return Organization.objects.create(
        name=f"Other Organization {uuid.uuid4().hex[:8]}"
    )


@pytest.fixture
def other_user(db, other_organization):
    return User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_organization,
    )


def create_observe_span_for_workspace(organization, workspace, suffix="other"):
    """Create an Observe project, trace, and root span in a specific workspace."""
    project = Project.no_workspace_objects.create(
        name=f"Observe Project {suffix} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.no_workspace_objects.create(
        project=project,
        name=f"Trace {suffix}",
        input={"prompt": f"Input {suffix}"},
        output={"response": f"Output {suffix}"},
    )
    span = ObservationSpan.no_workspace_objects.create(
        id=f"observe_{suffix}_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name=f"Observe Span {suffix}",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=2),
        end_time=timezone.now() - timedelta(seconds=1),
        input={"messages": [{"role": "user", "content": f"Input {suffix}"}]},
        output={"choices": [{"message": {"content": f"Output {suffix}"}}]},
        model="gpt-4",
        status="OK",
    )
    return project, trace, span


def ch_only_span_row(project, trace_id, span_id, parent_span_id=""):
    now = timezone.now()
    return {
        "id": span_id,
        "project_id": str(project.id),
        "trace_id": str(trace_id),
        "parent_span_id": parent_span_id,
        "org_id": str(project.organization_id),
        "name": "CH-only Root Span",
        "observation_type": "llm",
        "operation_name": "",
        "start_time": now - timedelta(seconds=2),
        "end_time": now - timedelta(seconds=1),
        "input": {"messages": [{"role": "user", "content": "hello"}]},
        "output": {"choices": [{"message": {"content": "hi"}}]},
        "model": "gpt-4",
        "provider": "openai",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "latency_ms": 100,
        "cost": 0.001,
        "status": "OK",
        "status_message": "",
        "tags": [],
        "metadata": {},
        "span_events": [],
        "span_attributes": {},
        "resource_attributes": {},
        "created_at": now,
        "updated_at": now,
        "deleted": False,
    }


@pytest.fixture
def dataset(db, organization, user, workspace):
    """Create a test dataset."""
    return Dataset.objects.create(
        id=uuid.uuid4(),
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user=user,
    )


@pytest.fixture
def dataset_columns(db, dataset):
    """Create test columns for a dataset."""
    columns = []
    for name in ["input", "output"]:
        col = Column.objects.create(
            id=uuid.uuid4(),
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=dataset,
        )
        columns.append(col)
    dataset.column_order = [str(c.id) for c in columns]
    dataset.column_config = {str(c.id): {"is_visible": True} for c in columns}
    dataset.save()
    return columns


@pytest.fixture
def observe_spans(db, observe_project, session_trace):
    """Create observation spans for observe project."""
    from datetime import timedelta

    from django.utils import timezone

    from tracer.models.observation_span import ObservationSpan

    spans = []
    for i in range(3):
        span_id = f"observe_span_{i}_{uuid.uuid4().hex[:8]}"
        span = ObservationSpan.objects.create(
            id=span_id,
            project=observe_project,
            trace=session_trace,
            name=f"Observe Span {i}",
            observation_type="llm",
            start_time=timezone.now() - timedelta(seconds=10 - i),
            end_time=timezone.now() - timedelta(seconds=9 - i),
            input={"messages": [{"role": "user", "content": f"Input {i}"}]},
            output={"choices": [{"message": {"content": f"Output {i}"}}]},
            model="gpt-4",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            cost=0.001,
            latency_ms=100,
            status="OK",
        )
        spans.append(span)
    return spans


@pytest.mark.integration
@pytest.mark.api
class TestDatasetRootCrudAPI:
    """Tests for generated /tracer/dataset/ root CRUD aliases."""

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_root_create_uses_request_scope_and_defaults_observe_source(
        self,
        mock_check_allowed,
        auth_client,
        organization,
        workspace,
        user,
        other_organization,
        other_user,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        response = auth_client.post(
            "/tracer/dataset/",
            {
                "name": "Root CRUD Observe Dataset",
                "organization": str(other_organization.id),
                "user": str(other_user.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = get_result(response)
        assert data["organization"] == str(organization.id)
        assert data["user"] == str(user.id)
        assert data["source"] == DatasetSourceChoices.OBSERVE.value

        dataset = Dataset.no_workspace_objects.get(id=data["id"])
        assert dataset.organization_id == organization.id
        assert dataset.workspace_id == workspace.id
        assert dataset.user_id == user.id
        assert dataset.source == DatasetSourceChoices.OBSERVE.value
        assert not Dataset.no_workspace_objects.filter(
            name="Root CRUD Observe Dataset",
            organization=other_organization,
        ).exists()

    @pytest.mark.requires_ee
    def test_root_create_refuses_when_dataset_limit_reached(
        self, auth_client, organization
    ):
        with (
            patch(
                "tracer.views.dataset.check_if_dataset_creation_is_allowed"
            ) as mock_check,
            patch("ee.usage.utils.usage_entries.call_websocket") as websocket,
        ):
            mock_check.return_value = DatasetLimitCheck(
                DatasetLimitOutcome.LIMIT_REACHED, limit=3
            )
            response = auth_client.post(
                "/tracer/dataset/",
                {"name": "Over Limit Root Dataset"},
                format="json",
            )

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["message"] == get_error_message(
            "DATASET_CREATE_LIMIT_REACHED"
        )
        websocket.assert_called_once()
        assert websocket.call_args.args[0] == str(organization.id)
        assert not Dataset.no_workspace_objects.filter(
            name="Over Limit Root Dataset", organization=organization
        ).exists()

    @pytest.mark.requires_ee
    def test_root_create_answers_503_when_limit_unverified(
        self, auth_client, organization
    ):
        with patch(
            "tracer.views.dataset.check_if_dataset_creation_is_allowed"
        ) as mock_check:
            mock_check.return_value = DatasetLimitCheck(DatasetLimitOutcome.UNVERIFIED)
            response = auth_client.post(
                "/tracer/dataset/",
                {"name": "Unverified Limit Root Dataset"},
                format="json",
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json().get("code") == "dataset_limit_check_failed"
        assert not Dataset.no_workspace_objects.filter(
            name="Unverified Limit Root Dataset", organization=organization
        ).exists()

    def test_root_create_without_workspace_is_refused(self, auth_client, organization):
        with (
            patch("tracer.views.dataset._request_workspace", return_value=None),
            patch(
                "tracer.views.dataset.DatasetView._no_workspace_read_allowed",
                return_value=False,
            ),
        ):
            response = auth_client.post(
                "/tracer/dataset/",
                {"name": "No Workspace Root Dataset"},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert get_error_message("PROJECT_NOT_FOUND") in str(response.json())
        assert not Dataset.no_workspace_objects.filter(
            name="No Workspace Root Dataset", organization=organization
        ).exists()

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_root_create_rejects_duplicate_name_in_workspace(
        self, mock_check_allowed, auth_client, organization, workspace
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        first = auth_client.post(
            "/tracer/dataset/", {"name": "Duplicate Root Name"}, format="json"
        )
        assert first.status_code == status.HTTP_201_CREATED

        second = auth_client.post(
            "/tracer/dataset/", {"name": "Duplicate Root Name"}, format="json"
        )
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            Dataset.no_workspace_objects.filter(
                name="Duplicate Root Name",
                organization=organization,
                workspace=workspace,
            ).count()
            == 1
        )

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_root_create_ignores_client_source_and_model_type(
        self, mock_check_allowed, auth_client
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        response = auth_client.post(
            "/tracer/dataset/",
            {
                "name": "Server Owned Fields Dataset",
                "source": DatasetSourceChoices.SDK.value,
                "model_type": ModelTypes.BINARY_CF.value,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        data = get_result(response)
        stored = Dataset.no_workspace_objects.get(id=data["id"])
        assert stored.source == DatasetSourceChoices.OBSERVE.value
        assert stored.model_type == ModelTypes.GENERATIVE_LLM.value

    def test_root_patch_cannot_change_source_or_model_type(self, auth_client, dataset):
        response = auth_client.patch(
            f"/tracer/dataset/{dataset.id}/",
            {
                "source": DatasetSourceChoices.SDK.value,
                "model_type": ModelTypes.BINARY_CF.value,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        dataset.refresh_from_db()
        assert dataset.source == DatasetSourceChoices.OBSERVE.value
        assert dataset.model_type == ModelTypes.GENERATIVE_LLM.value

    def test_root_list_detail_update_and_delete_are_request_scoped(
        self,
        auth_client,
        dataset,
        organization,
        workspace,
        user,
        other_workspace,
        other_organization,
        other_user,
    ):
        hidden_dataset = Dataset.no_workspace_objects.create(
            id=uuid.uuid4(),
            name="Hidden Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.OBSERVE.value,
            user=user,
        )

        list_response = auth_client.get("/tracer/dataset/?name=Dataset", format="json")
        assert list_response.status_code == status.HTTP_200_OK
        rows = get_result_rows(list_response)
        assert isinstance(rows, list)
        ids = {row["id"] for row in rows}
        assert str(dataset.id) in ids
        assert str(hidden_dataset.id) not in ids

        hidden_detail = auth_client.get(f"/tracer/dataset/{hidden_dataset.id}/")
        assert hidden_detail.status_code == status.HTTP_404_NOT_FOUND

        put_response = auth_client.put(
            f"/tracer/dataset/{dataset.id}/",
            {
                "name": "Root CRUD Replaced",
                "organization": str(other_organization.id),
                "user": str(other_user.id),
                "model_type": ModelTypes.GENERATIVE_LLM.value,
                "source": DatasetSourceChoices.OBSERVE.value,
            },
            format="json",
        )
        assert put_response.status_code == status.HTTP_200_OK

        patch_response = auth_client.patch(
            f"/tracer/dataset/{dataset.id}/",
            {
                "name": "Root CRUD Patched",
                "organization": str(other_organization.id),
                "user": str(other_user.id),
            },
            format="json",
        )
        assert patch_response.status_code == status.HTTP_200_OK

        dataset.refresh_from_db()
        assert dataset.name == "Root CRUD Patched"
        assert dataset.organization_id == organization.id
        assert dataset.workspace_id == workspace.id
        assert dataset.user_id == user.id

        hidden_patch = auth_client.patch(
            f"/tracer/dataset/{hidden_dataset.id}/",
            {"name": "Leaked Root Patch"},
            format="json",
        )
        assert hidden_patch.status_code == status.HTTP_404_NOT_FOUND

        delete_response = auth_client.delete(f"/tracer/dataset/{dataset.id}/")
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT
        dataset.refresh_from_db()
        assert dataset.deleted is True
        assert dataset.deleted_at is not None

        hidden_dataset.refresh_from_db()
        assert hidden_dataset.name == "Hidden Other Workspace Dataset"
        assert hidden_dataset.deleted is False


@pytest.mark.integration
@pytest.mark.api
class TestAddToNewDatasetAPI:
    """Tests for POST /tracer/dataset/add_to_new_dataset/ endpoint."""

    def test_unauthenticated_request(self, api_client):
        """Unauthenticated requests should be rejected."""
        response = api_client.post("/tracer/dataset/add_to_new_dataset/", {})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_missing_required_fields(self, auth_client):
        """Request without required fields should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_missing_mappingConfig(self, auth_client, observe_project, observe_spans):
        """Request without mappingConfig should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset",
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_empty_mappingConfig(self, auth_client, observe_project, observe_spans):
        """Request with empty mappingConfig should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset",
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_missing_project_derives_from_spans(
        self, mock_check_allowed, mock_task, auth_client, observe_spans, ch_seed
    ):
        """Request without project derives it from selected spans."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset",
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [{"col_name": "input", "data_type": "text"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_no_spans_or_traces_provided(self, auth_client, observe_project):
        """Request without spanIds or traceIds should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset",
                "project": str(observe_project.id),
                "mapping_config": [{"col_name": "input", "data_type": "text"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @TRAJECTORY_REFUSALS
    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_trajectory_refusal_answers_typed_503_and_writes_nothing(
        self,
        mock_task,
        auth_client,
        organization,
        observe_project,
        code,
        retry_after,
    ):
        """Selected spans whose content cannot be read exactly reach the
        global handler, not a 500 carrying the raw error code. The selection
        is read before the dataset is stored, so no dataset is left behind."""
        error = trajectory_refusal(code)
        with patch("tracer.views.dataset._span_ids_for_span_ids", side_effect=error):
            response = auth_client.post(
                "/tracer/dataset/add_to_new_dataset/",
                {
                    "new_dataset_name": "Refused Dataset",
                    "project": str(observe_project.id),
                    "span_ids": ["span-1"],
                    "mapping_config": [{"col_name": "input", "data_type": "text"}],
                },
                format="json",
            )

        assert_typed_trajectory_503(response, retry_after)
        assert not Dataset.no_workspace_objects.filter(
            name="Refused Dataset", organization=organization
        ).exists()
        mock_task.delay.assert_not_called()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_success_with_spanIds(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        workspace,
        observe_project,
        observe_spans,
        ch_seed,
    ):
        """Successfully create dataset with spanIds."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset From Spans",
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"},
                    {"col_name": "output", "span_field": "output", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert "dataset_id" in result
        assert result["dataset_name"] == "New Dataset From Spans"
        assert result["status"] == "processing"

        # Verify dataset was created
        dataset = Dataset.objects.get(id=result["dataset_id"])
        assert dataset.name == "New Dataset From Spans"
        assert dataset.source == DatasetSourceChoices.OBSERVE.value
        assert dataset.workspace_id == workspace.id

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_success_with_ch_only_span_ids_without_project(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        ch_seed,
    ):
        """Span ids derive their project from ClickHouse, not PG spans."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        trace_id = uuid.uuid4()
        span_id = f"ch_span_{uuid.uuid4().hex[:16]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        assert not ObservationSpan.no_workspace_objects.filter(id=span_id).exists()

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset From CH Spans",
                "span_ids": [span_id],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.delay.assert_called_once()
        assert mock_task.delay.call_args.args[0] == [span_id]

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_traces_from_two_projects_without_project_are_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        sibling_project,
        ch_seed,
    ):
        """Mixed-project trace selections without project fail with 400."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        trace_a = uuid.uuid4()
        trace_b = uuid.uuid4()
        span_a = f"root_a_{uuid.uuid4().hex[:8]}"
        span_b = f"root_b_{uuid.uuid4().hex[:8]}"
        ch_seed(
            [
                ch_only_span_row(observe_project, trace_a, span_a),
                ch_only_span_row(sibling_project, trace_b, span_b),
            ]
        )
        dataset_name = f"Mixed Project Dataset {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": dataset_name,
                "source_kind": "trace",
                "trace_ids": [str(trace_a), str(trace_b)],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "more than one project" in str(response.data).lower()
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(name=dataset_name).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_success_with_traceIds(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        session_trace,
        observe_spans,
        ch_seed,
    ):
        """Successfully create dataset with traceIds."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset From Traces",
                "project": str(observe_project.id),
                "trace_ids": [str(session_trace.id)],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert "dataset_id" in result
        assert result["status"] == "processing"

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_success_with_ch_only_trace_ids(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        ch_seed,
    ):
        """Trace ids no longer need PG Trace/ObservationSpan rows to export."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        trace_id = uuid.uuid4()
        span_id = f"ch_root_{uuid.uuid4().hex[:16]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        assert not Trace.no_workspace_objects.filter(id=trace_id).exists()

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset From CH Traces",
                "project": str(observe_project.id),
                "trace_ids": [str(trace_id)],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.delay.assert_called_once()
        assert mock_task.delay.call_args.args[0] == [span_id]

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_success_with_selectAll(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        observe_spans,
        ch_seed,
    ):
        """Successfully create dataset with selectAll=True."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "New Dataset Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "span_ids": [],  # Exclude none
                "mapping_config": [
                    {"col_name": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["status"] == "processing"

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_duplicate_dataset_name(
        self, mock_check_allowed, auth_client, observe_project, observe_spans, dataset
    ):
        """Creating dataset with existing name should return 400."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": dataset.name,  # Duplicate name
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [
                    {"col_name": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_duplicate_dataset_name_in_same_org_other_workspace_is_allowed(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        user,
        workspace,
        other_workspace,
        observe_project,
        observe_spans,
        ch_seed,
    ):
        """Same-org duplicate names outside the active workspace do not block create."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        ch_seed(observe_spans)
        dataset_name = f"Cross Workspace Name {uuid.uuid4().hex[:8]}"
        Dataset.no_workspace_objects.create(
            id=uuid.uuid4(),
            name=dataset_name,
            organization=organization,
            workspace=other_workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.OBSERVE.value,
            user=user,
        )

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": dataset_name,
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [
                    {"col_name": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        created = Dataset.no_workspace_objects.get(id=result["dataset_id"])
        assert created.workspace_id == workspace.id

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_other_workspace_span_ids_do_not_create_dataset(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        other_workspace,
        ch_seed,
    ):
        """Selected spans from another workspace are hidden before dataset creation."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        _, _, other_span = create_observe_span_for_workspace(
            organization, other_workspace, suffix="new_dataset_guard"
        )
        ch_seed(other_span)
        dataset_name = f"Hidden Span Dataset {uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": dataset_name,
                "span_ids": [other_span.id],
                "mapping_config": [
                    {"col_name": "input", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Dataset.no_workspace_objects.filter(
            name=dataset_name,
            organization=organization,
        ).exists()
        mock_task.delay.assert_not_called()

    @pytest.mark.requires_ee
    def test_dataset_creation_limit_reached(
        self, auth_client, organization, observe_project, observe_spans
    ):
        """A reached limit answers like every other dataset-create route.

        429 with the plan-limit message, plus the upgrade alert the frontend
        shows for a 429 (it drops the 429 itself). No usage row is written:
        this route never recorded DATASET_ADD usage, and the limit counts
        Dataset rows, not usage rows. It is a quota refusal, not a failure,
        so nothing is logged as an error.
        """
        from ee.usage.models.usage import APICallLog

        with (
            patch(
                "tracer.views.dataset.check_if_dataset_creation_is_allowed"
            ) as mock_check,
            patch("ee.usage.utils.usage_entries.call_websocket") as websocket,
            patch("tracer.views.dataset.logger") as logger,
        ):
            mock_check.return_value = DatasetLimitCheck(
                DatasetLimitOutcome.LIMIT_REACHED, limit=3
            )

            response = auth_client.post(
                "/tracer/dataset/add_to_new_dataset/",
                {
                    "new_dataset_name": "Limited Dataset",
                    "project": str(observe_project.id),
                    "span_ids": [s.id for s in observe_spans],
                    "mapping_config": [
                        {"col_name": "input", "data_type": "text"},
                    ],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["message"] == get_error_message(
            "DATASET_CREATE_LIMIT_REACHED"
        )
        websocket.assert_called_once()
        assert websocket.call_args.args[0] == str(organization.id)
        alert = websocket.call_args.kwargs["message"]
        assert alert["alert_title"] == get_error_message("RESOURCE_ALERT_TITLE").format(
            "Dataset"
        )
        assert "supports only 3 dataset" in alert["alert_description"]
        assert not APICallLog.objects.filter(
            organization=organization,
            api_call_type__name=APICallTypeChoices.DATASET_ADD.value,
        ).exists()
        assert not Dataset.no_workspace_objects.filter(
            name="Limited Dataset", organization=organization
        ).exists()
        logger.exception.assert_not_called()

    @pytest.mark.requires_ee
    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_reached_limit_still_refuses_when_the_alert_cannot_be_sent(
        self, mock_task, auth_client, organization, observe_project, observe_spans
    ):
        """A failed websocket push never turns the refusal into a creation."""
        with (
            patch(
                "tracer.views.dataset.check_if_dataset_creation_is_allowed",
                return_value=DatasetLimitCheck(
                    DatasetLimitOutcome.LIMIT_REACHED, limit=3
                ),
            ),
            patch(
                "ee.usage.utils.usage_entries.call_websocket",
                side_effect=ConnectionError("websocket relay down"),
            ) as websocket,
        ):
            response = auth_client.post(
                "/tracer/dataset/add_to_new_dataset/",
                {
                    "new_dataset_name": "Alert Down Dataset",
                    "project": str(observe_project.id),
                    "span_ids": [s.id for s in observe_spans],
                    "mapping_config": [
                        {"col_name": "input", "data_type": "text"},
                    ],
                },
                format="json",
            )

        websocket.assert_called_once()
        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["message"] == get_error_message(
            "DATASET_CREATE_LIMIT_REACHED"
        )
        assert not Dataset.no_workspace_objects.filter(
            name="Alert Down Dataset", organization=organization
        ).exists()
        mock_task.delay.assert_not_called()

    @pytest.mark.requires_ee
    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_denied_entitlement_answers_429_with_upgrade_alert(
        self, mock_task, auth_client, organization, observe_project, observe_spans
    ):
        """The real check, not a mocked outcome, drives the same refusal."""
        from ee.usage.schemas.events import CheckResult

        denied = CheckResult(allowed=False, error_code="ENTITLEMENT_LIMIT", limit=2)

        with (
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                return_value=denied,
            ),
            patch("ee.usage.utils.usage_entries.call_websocket") as websocket,
        ):
            response = auth_client.post(
                "/tracer/dataset/add_to_new_dataset/",
                {
                    "new_dataset_name": "Denied Dataset",
                    "project": str(observe_project.id),
                    "span_ids": [s.id for s in observe_spans],
                    "mapping_config": [
                        {"col_name": "input", "data_type": "text"},
                    ],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert (
            "supports only 2 dataset"
            in (websocket.call_args.kwargs["message"]["alert_description"])
        )
        mock_task.delay.assert_not_called()

    @pytest.mark.parametrize(
        ("is_cloud", "expected_status"),
        [(True, status.HTTP_503_SERVICE_UNAVAILABLE), (False, status.HTTP_200_OK)],
    )
    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_entitlement_error_refuses_creation_on_cloud_only(
        self,
        mock_task,
        auth_client,
        organization,
        observe_project,
        observe_spans,
        ch_seed,
        is_cloud,
        expected_status,
    ):
        """An erroring dataset entitlement check refuses on cloud with a retry."""
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=is_cloud),
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                side_effect=RedisError("entitlement cache unavailable"),
            ),
        ):
            response = auth_client.post(
                "/tracer/dataset/add_to_new_dataset/",
                {
                    "new_dataset_name": "Unverified Dataset",
                    "project": str(observe_project.id),
                    "span_ids": [s.id for s in observe_spans],
                    "mapping_config": [
                        {"col_name": "input", "data_type": "text"},
                    ],
                },
                format="json",
            )

        assert response.status_code == expected_status
        if is_cloud:
            assert response.json()["code"] == "dataset_limit_check_failed"
            assert response.json()["message"] == get_error_message(
                "DATASET_LIMIT_CHECK_FAILED"
            )
        assert (
            Dataset.no_workspace_objects.filter(
                name="Unverified Dataset", organization=organization
            ).exists()
            is not is_cloud
        )


@pytest.mark.django_db
class TestCreateNewDatasetEntitlement:
    """create_new_dataset must act on the typed entitlement outcome."""

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_denied_entitlement_blocks_creation(
        self, mock_check, organization, workspace, user
    ):
        from model_hub.views.utils.dataset_limit import DatasetLimitReached
        from tracer.views.dataset import create_new_dataset

        mock_check.return_value = DatasetLimitCheck(
            DatasetLimitOutcome.LIMIT_REACHED, limit=3
        )

        with pytest.raises(DatasetLimitReached):
            create_new_dataset("Blocked Dataset", organization, workspace, user.id)

        mock_check.assert_called_once_with(organization)
        assert not Dataset.no_workspace_objects.filter(
            name="Blocked Dataset", organization=organization
        ).exists()

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_allowed_entitlement_creates_dataset(
        self, mock_check, organization, workspace, user
    ):
        from tracer.views.dataset import create_new_dataset

        mock_check.return_value = DATASET_LIMIT_ALLOWED

        dataset = create_new_dataset(
            "Allowed Dataset", organization, workspace, user.id
        )

        assert dataset.name == "Allowed Dataset"


@pytest.mark.integration
@pytest.mark.api
class TestAddToExistingDatasetAPI:
    """Tests for POST /tracer/dataset/add_to_existing_dataset/ endpoint."""

    def test_unauthenticated_request(self, api_client):
        """Unauthenticated requests should be rejected."""
        response = api_client.post("/tracer/dataset/add_to_existing_dataset/", {})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_missing_required_fields(self, auth_client):
        """Request without required fields should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_missing_datasetId(self, auth_client, observe_spans):
        """Request without datasetId should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_dataset_not_found(self, auth_client, observe_spans):
        """Request with non-existent datasetId should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(uuid.uuid4()),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_no_spans_or_traces_provided(self, auth_client, dataset, dataset_columns):
        """Request without spanIds or traceIds should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize(
        "selection_payload,expected_error",
        [
            (
                {"trace_ids": ["00000000-0000-4000-8000-000000000001"]},
                "No rows match the selection.",
            ),
            (
                {"span_ids": ["00000000-0000-4000-8000-000000000002"]},
                "No rows match the selection.",
            ),
            # The user page sends select-all with no project.
            (
                {"select_all": True, "project": None, "filters": [], "trace_ids": []},
                "Send the project with select all.",
            ),
        ],
    )
    def test_empty_resolved_selection_adds_no_columns(
        self,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        selection_payload,
        expected_error,
    ):
        before_count = Column.no_workspace_objects.filter(
            dataset=dataset, deleted=False
        ).count()
        before_order = list(dataset.column_order or [])

        payload = {
            "dataset_id": str(dataset.id),
            "project": str(observe_project.id),
            "mapping_config": [{"col_name": "input", "span_field": "input"}],
            "new_mapping_config": [
                {"col_name": "zz_new", "span_field": "input", "data_type": "text"}
            ],
            **selection_payload,
        }
        if payload.get("project") is None:
            payload.pop("project", None)

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_error in str(response.json())
        assert (
            Column.no_workspace_objects.filter(dataset=dataset, deleted=False).count()
            == before_count
        )
        assert not Column.no_workspace_objects.filter(
            dataset=dataset, name="zz_new", deleted=False
        ).exists()
        dataset.refresh_from_db()
        assert list(dataset.column_order or []) == before_order

    def test_add_to_new_dataset_empty_selection_creates_no_dataset(
        self,
        auth_client,
        organization,
        observe_project,
    ):
        before_count = Dataset.no_workspace_objects.filter(
            organization=organization, deleted=False
        ).count()

        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "Empty Selection Orphan Check",
                "project": str(observe_project.id),
                "trace_ids": ["00000000-0000-4000-8000-000000000003"],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"}
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "No rows match the selection." in str(response.json())
        assert (
            Dataset.no_workspace_objects.filter(
                organization=organization, deleted=False
            ).count()
            == before_count
        )
        assert not Dataset.no_workspace_objects.filter(
            organization=organization,
            name="Empty Selection Orphan Check",
            deleted=False,
        ).exists()

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_add_to_new_dataset_select_all_without_project_is_refused(
        self, mock_check_allowed, auth_client, organization
    ):
        # The user page sends select-all with no project.
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        response = auth_client.post(
            "/tracer/dataset/add_to_new_dataset/",
            {
                "new_dataset_name": "Select All Without Project",
                "select_all": True,
                "filters": [],
                "trace_ids": [],
                "source_kind": "trace",
                "mapping_config": [
                    {"col_name": "input", "span_field": "input", "data_type": "text"}
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Send the project with select all." in str(response.json())
        assert not Dataset.no_workspace_objects.filter(
            organization=organization,
            name="Select All Without Project",
        ).exists()

    def test_column_not_found(self, auth_client, dataset, observe_spans):
        """Request with non-existent column name should return 400."""
        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [
                    {"col_name": "nonexistent_column", "span_field": "input"}
                ],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @TRAJECTORY_REFUSALS
    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_trajectory_refusal_answers_typed_503_and_writes_nothing(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        code,
        retry_after,
    ):
        """Selected spans whose content cannot be read exactly reach the
        global handler, not a 500 carrying the raw error code. The selection
        is read before any column is added, so the dataset is unchanged."""
        error = trajectory_refusal(code)
        with patch("tracer.views.dataset._span_ids_for_span_ids", side_effect=error):
            response = auth_client.post(
                "/tracer/dataset/add_to_existing_dataset/",
                {
                    "dataset_id": str(dataset.id),
                    "project": str(observe_project.id),
                    "span_ids": ["span-1"],
                    "mapping_config": [{"col_name": "input", "span_field": "input"}],
                    "new_mapping_config": [{"col_name": "model", "data_type": "text"}],
                },
                format="json",
            )

        assert_typed_trajectory_503(response, retry_after)
        assert not Column.objects.filter(dataset=dataset, name="model").exists()
        mock_task.delay.assert_not_called()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_success_with_spanIds(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        observe_spans,
        ch_seed,
    ):
        """Successfully add to existing dataset with spanIds."""
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                    {"col_name": "output", "span_field": "output"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["dataset_id"] == str(dataset.id)
        assert result["status"] == "processing"

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_success_with_ch_only_span_ids_without_project(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        ch_seed,
    ):
        """Existing dataset import resolves selected span ids from ClickHouse."""
        mock_task.delay.return_value = None
        trace_id = uuid.uuid4()
        span_id = f"ch_existing_span_{uuid.uuid4().hex[:16]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        assert not ObservationSpan.no_workspace_objects.filter(id=span_id).exists()

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "span_ids": [span_id],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.delay.assert_called_once()
        assert mock_task.delay.call_args.args[0] == [span_id]

    @pytest.mark.parametrize("reverse_order", [False, True])
    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_traces_from_two_projects_without_project_are_refused(
        self,
        mock_task,
        reverse_order,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        sibling_project,
        ch_seed,
    ):
        """Mixed-project trace selections without project fail in either order."""
        trace_a = uuid.uuid4()
        trace_b = uuid.uuid4()
        span_a = f"root_a_{uuid.uuid4().hex[:8]}"
        span_b = f"root_b_{uuid.uuid4().hex[:8]}"
        ch_seed(
            [
                ch_only_span_row(observe_project, trace_a, span_a),
                ch_only_span_row(sibling_project, trace_b, span_b),
            ]
        )
        trace_ids = (
            [str(trace_b), str(trace_a)]
            if reverse_order
            else [str(trace_a), str(trace_b)]
        )
        cols_before = Column.objects.filter(dataset=dataset).count()

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "source_kind": "trace",
                "trace_ids": trace_ids,
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "more than one project" in str(response.data).lower()
        mock_task.delay.assert_not_called()
        assert Column.objects.filter(dataset=dataset).count() == cols_before

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_span_ids_from_two_projects_without_project_are_refused(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        sibling_project,
        ch_seed,
    ):
        """Mixed-project span_ids selections without project fail with 400."""
        span_a = f"span_a_{uuid.uuid4().hex[:8]}"
        span_b = f"span_b_{uuid.uuid4().hex[:8]}"
        ch_seed(
            [
                ch_only_span_row(observe_project, uuid.uuid4(), span_a),
                ch_only_span_row(sibling_project, uuid.uuid4(), span_b),
            ]
        )
        cols_before = Column.objects.filter(dataset=dataset).count()

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "span_ids": [span_a, span_b],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "more than one project" in str(response.data).lower()
        mock_task.delay.assert_not_called()
        assert Column.objects.filter(dataset=dataset).count() == cols_before

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_success_with_traceIds(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        session_trace,
        observe_spans,
        ch_seed,
    ):
        """Successfully add to existing dataset with traceIds."""
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "trace_ids": [str(session_trace.id)],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["status"] == "processing"

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_success_with_ch_only_trace_ids(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        ch_seed,
    ):
        """Existing dataset import resolves selected trace roots from ClickHouse."""
        mock_task.delay.return_value = None
        trace_id = uuid.uuid4()
        span_id = f"ch_existing_root_{uuid.uuid4().hex[:16]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        assert not Trace.no_workspace_objects.filter(id=trace_id).exists()

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "trace_ids": [str(trace_id)],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        mock_task.delay.assert_called_once()
        assert mock_task.delay.call_args.args[0] == [span_id]

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_success_with_selectAll(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        observe_spans,
        ch_seed,
    ):
        """Successfully add to existing dataset with selectAll=True."""
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "select_all": True,
                "span_ids": [],  # Exclude none
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["status"] == "processing"

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_success_with_newMappingConfig(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        observe_spans,
        ch_seed,
    ):
        """Successfully add to existing dataset with new columns."""
        mock_task.delay.return_value = None
        ch_seed(observe_spans)

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [
                    {"col_name": "input", "span_field": "input"},
                ],
                "new_mapping_config": [
                    {"col_name": "model", "span_field": "model", "data_type": "text"},
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["status"] == "processing"

        # Verify new column was created
        new_column = Column.objects.filter(dataset=dataset, name="model").first()
        assert new_column is not None

    def test_deleted_dataset(self, auth_client, dataset, observe_spans):
        """Request with deleted dataset should return 400."""
        dataset.deleted = True
        dataset.save()

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_dataset_from_different_organization(
        self, auth_client, observe_spans, workspace
    ):
        """Request with dataset from different organization should return 400."""
        other_org = Organization.objects.create(name="Other Organization")
        other_dataset = Dataset.objects.create(
            id=uuid.uuid4(),
            name="Other Dataset",
            organization=other_org,
            workspace=workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.OBSERVE.value,
        )

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(other_dataset.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_dataset_from_same_org_other_workspace_is_hidden(
        self,
        mock_task,
        auth_client,
        organization,
        user,
        other_workspace,
        observe_spans,
    ):
        """Existing-dataset add cannot mutate a dataset from another workspace."""
        mock_task.delay.return_value = None
        other_dataset = Dataset.no_workspace_objects.create(
            id=uuid.uuid4(),
            name="Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
            model_type=ModelTypes.GENERATIVE_LLM.value,
            source=DatasetSourceChoices.OBSERVE.value,
            user=user,
        )
        Column.objects.create(
            id=uuid.uuid4(),
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
            dataset=other_dataset,
        )

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(other_dataset.id),
                "span_ids": [s.id for s in observe_spans],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_task.delay.assert_not_called()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_other_workspace_span_ids_do_not_dispatch_to_existing_dataset(
        self,
        mock_task,
        auth_client,
        organization,
        other_workspace,
        dataset,
        dataset_columns,
        ch_seed,
    ):
        """Existing-dataset add ignores same-org span ids outside active workspace."""
        mock_task.delay.return_value = None
        _, _, other_span = create_observe_span_for_workspace(
            organization, other_workspace, suffix="existing_dataset_guard"
        )
        ch_seed(other_span)

        response = auth_client.post(
            "/tracer/dataset/add_to_existing_dataset/",
            {
                "dataset_id": str(dataset.id),
                "span_ids": [other_span.id],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestProcessSpansChunkTask:
    def test_processes_export_cells_from_clickhouse_seed(
        self,
        organization,
        workspace,
        user,
        dataset,
        dataset_columns,
        observe_spans,
        ch_seed,
    ):
        from model_hub.models.develop_dataset import Cell, Row
        from tracer.services.dataset_export_scope import export_scope
        from tracer.tasks.dataset import process_spans_chunk_task

        span = observe_spans[0]
        ch_seed([span])
        column_span_mapping_data = [
            {
                "column_id": str(dataset_columns[0].id),
                "column_name": "input",
                "span_field": "input",
            },
            {
                "column_id": str(dataset_columns[1].id),
                "column_name": "output",
                "span_field": "output",
            },
        ]

        result = process_spans_chunk_task.run_sync(
            [span.id],
            str(dataset.id),
            column_span_mapping_data,
            str(span.project_id),
            str(span.project.organization_id),
            scope=export_scope(organization, workspace, user),
        )

        assert result == {"rows_created": 1, "cells_created": 2}
        row = Row.objects.get(dataset=dataset)
        values = {
            str(cell.column_id): cell.value
            for cell in Cell.objects.filter(dataset=dataset, row=row)
        }
        assert "Input 0" in values[str(dataset_columns[0].id)]
        assert "Output 0" in values[str(dataset_columns[1].id)]

    def test_unkeyed_chunk_emits_dataset_storage_usage(
        self,
        organization,
        workspace,
        user,
        dataset,
        dataset_columns,
        observe_spans,
        ch_seed,
    ):
        from model_hub.models.develop_dataset import Cell, Row
        from tracer.services.dataset_export_scope import export_scope
        from tracer.tasks.dataset import process_spans_chunk_task

        span = observe_spans[0]
        ch_seed([span])
        column_span_mapping_data = [
            {
                "column_id": str(dataset_columns[0].id),
                "column_name": "input",
                "span_field": "input",
            },
            {
                "column_id": str(dataset_columns[1].id),
                "column_name": "output",
                "span_field": "output",
            },
        ]

        with patch("ee.usage.services.emitter.emit") as mock_emit:
            result = process_spans_chunk_task.run_sync(
                [span.id],
                str(dataset.id),
                column_span_mapping_data,
                str(span.project_id),
                str(span.project.organization_id),
                scope=export_scope(organization, workspace, user),
            )

        assert result == {"rows_created": 1, "cells_created": 2}
        row = Row.objects.get(dataset=dataset)
        cells = list(Cell.objects.filter(dataset=dataset, row=row))
        expected_bytes = sum(len(str(c.value or "").encode()) for c in cells)

        mock_emit.assert_called_once()
        event = mock_emit.call_args.args[0]
        assert event.event_type == "dataset_row_from_spans"
        assert event.org_id == str(organization.id)
        assert event.amount == expected_bytes
        assert event.properties["source_id"] == str(dataset.id)
        assert event.properties["rows_created"] == 1

    def test_keyed_chunk_does_not_emit_inline(
        self,
        organization,
        workspace,
        user,
        dataset,
        dataset_columns,
        observe_spans,
        ch_seed,
    ):
        from tracer.services.dataset_export_scope import export_scope
        from tracer.tasks.dataset import process_spans_chunk_task

        span = observe_spans[0]
        ch_seed([span])
        column_span_mapping_data = [
            {
                "column_id": str(dataset_columns[0].id),
                "column_name": "input",
                "span_field": "input",
            },
        ]

        with (
            patch("ee.usage.services.emitter.emit") as mock_emit,
            patch("tracer.tasks.dataset._publish_import_chunk_receipt"),
        ):
            process_spans_chunk_task.run_sync(
                [span.id],
                str(dataset.id),
                column_span_mapping_data,
                str(span.project_id),
                str(span.project.organization_id),
                scope=export_scope(organization, workspace, user),
                import_chunk=(str(uuid.uuid4()), 0),
            )

        mock_emit.assert_not_called()


# ---------------------------------------------------------------------------
# Select-all carries the grid's filters, so the dataset receives exactly the
# rows the grid counted (not every root span in the project). The grid always
# sends its ``created_at`` window, so the payloads below include it.
# ---------------------------------------------------------------------------


def _filter(column_id, filter_type, filter_op, filter_value):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def _seed_ch_traces(ch_seed, project, count, *, child_on_first=False, age=None):
    """Seed ``count`` CH-only traces with one root span each.

    Returns ``[(trace_id, root_span_id), ...]``. ``child_on_first`` adds a
    child span under the first root (fan-out must still give one row);
    ``age`` backdates every seeded span by that timedelta.
    """
    rows = []
    traces = []
    for i in range(count):
        trace_id = str(uuid.uuid4())
        root_id = f"ch_root_{i}_{uuid.uuid4().hex[:12]}"
        rows.append(ch_only_span_row(project, trace_id, root_id))
        traces.append((trace_id, root_id))
    if child_on_first and traces:
        trace_id, root_id = traces[0]
        rows.append(
            ch_only_span_row(
                project,
                trace_id,
                f"ch_child_{uuid.uuid4().hex[:12]}",
                parent_span_id=root_id,
            )
        )
    if age is not None:
        for row in rows:
            for key in ("start_time", "end_time", "created_at", "updated_at"):
                row[key] = row[key] - age
    ch_seed(rows)
    return traces


def _dispatched_span_ids(mock_task):
    return [
        span_id for call in mock_task.delay.call_args_list for span_id in call.args[0]
    ]


def _run_dispatched(dispatched_calls):
    """Run each dispatched ``(args, kwargs)`` chunk as the worker receives it:
    serialized, so every id arrives as a string."""
    from tracer.tasks.dataset import process_spans_chunk_task

    for call in dispatched_calls:
        args, kwargs = json.loads(json.dumps(call, default=str))
        process_spans_chunk_task.run_sync(*args, **kwargs)


def _grid_iso(value):
    """Format like the grid's ``Date.toISOString()``: ms precision, ``Z``."""
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _recent_window_filter():
    """The ``created_at`` window the grid sends with every list request."""
    now = timezone.now()
    return _filter(
        "created_at",
        "datetime",
        "between",
        [
            _grid_iso(now - timedelta(days=7)),
            _grid_iso(now + timedelta(minutes=5)),
        ],
    )


@pytest.mark.integration
@pytest.mark.api
class TestFilteredSelectAllAddsExactSelection:
    """Select-all with the grid's filters adds exactly the selected rows."""

    NEW_URL = "/tracer/dataset/add_to_new_dataset/"
    EXISTING_URL = "/tracer/dataset/add_to_existing_dataset/"
    MAPPING = [{"col_name": "input", "span_field": "input", "data_type": "text"}]

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_filter_narrows_select_all_to_matching_trace(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        """Reproduction: the project holds 3 traces, the filter matches 1."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        traces = _seed_ch_traces(ch_seed, observe_project, 3)
        target_trace_id, target_root_id = traces[1]

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Filtered Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "filters": [
                    _recent_window_filter(),
                    _filter("trace_id", "text", "equals", target_trace_id),
                ],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _dispatched_span_ids(mock_task) == [target_root_id]

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_time_window_excludes_rows_outside_it(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        """The grid's time window bounds select-all; older traces stay out."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        recent = _seed_ch_traces(ch_seed, observe_project, 2)
        _seed_ch_traces(ch_seed, observe_project, 3, age=timedelta(days=40))

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Windowed Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "filters": [_recent_window_filter()],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        dispatched = _dispatched_span_ids(mock_task)
        assert len(dispatched) == 2
        assert set(dispatched) == {root_id for _trace_id, root_id in recent}

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_deselected_traces_are_subtracted_and_one_row_per_trace(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        traces = _seed_ch_traces(ch_seed, observe_project, 4, child_on_first=True)
        deselected_trace_id, _deselected_root = traces[3]

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Select All Minus One",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [deselected_trace_id],
                "filters": [],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        dispatched = _dispatched_span_ids(mock_task)
        # 3 traces selected -> exactly 3 rows: the child span of the first
        # trace does not add a row, and the deselected trace is left out.
        assert len(dispatched) == 3
        assert set(dispatched) == {root_id for _trace_id, root_id in traces[:3]}

    @pytest.mark.parametrize(
        "with_window", [False, True], ids=["no_filters", "created_at_window"]
    )
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_selection_spanning_several_resolver_pages(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        ch_seed,
        monkeypatch,
        with_window,
    ):
        """Resolver continuations are followed until the selection is complete.

        The ``created_at_window`` case is the shape the grid always sends: page
        2 onwards resumes under the time window, and older traces stay out.
        """
        import tracer.views.dataset as dataset_views

        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_PAGE_SIZE", 2)
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        traces = _seed_ch_traces(ch_seed, observe_project, 5)
        if with_window:
            _seed_ch_traces(ch_seed, observe_project, 3, age=timedelta(days=40))

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Paged Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "filters": [_recent_window_filter()] if with_window else [],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        dispatched = _dispatched_span_ids(mock_task)
        assert len(dispatched) == 5
        assert set(dispatched) == {root_id for _trace_id, root_id in traces}

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_selection_over_page_ceiling_fails_closed(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        ch_seed,
        monkeypatch,
    ):
        import tracer.views.dataset as dataset_views

        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_PAGE_SIZE", 1)
        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_MAX_PAGES", 2)
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        _seed_ch_traces(ch_seed, observe_project, 3)

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Too Large Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "filters": [],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "too large" in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Too Large Select All"
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_short_pages_at_ceiling_are_not_reported_as_too_large(
        self, mock_check_allowed, mock_task, auth_client, observe_project, monkeypatch
    ):
        """Checkpoint pages (fewer ids than the page size) that use up the page
        ceiling mean the read did not finish, not that the selection is big."""
        import tracer.views.dataset as dataset_views
        from model_hub.services.bulk_selection import ResolveResult

        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_PAGE_SIZE", 5)
        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_MAX_PAGES", 2)
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED

        def checkpoint_page(**_kwargs):
            # A fresh continuation each call: progress, but no ids.
            return ResolveResult(
                ids=[], total_matching=0, truncated=True, continuation=object()
            )

        with patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            side_effect=checkpoint_page,
        ):
            response = auth_client.post(
                self.NEW_URL,
                {
                    "new_dataset_name": "Checkpointed Select All",
                    "project": str(observe_project.id),
                    "select_all": True,
                    "trace_ids": [],
                    "filters": [],
                    "mapping_config": self.MAPPING,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = str(response.json())
        assert "could not be read completely" in body
        assert "too large" not in body
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Checkpointed Select All"
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_every_resolver_page_shares_one_request_deadline(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        from model_hub.services.bulk_selection import ResolveResult
        from tracer.services.clickhouse.read_budget import ReadDeadline

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        traces = _seed_ch_traces(ch_seed, observe_project, 2)
        deadlines = []
        next_page = object()

        def two_pages(**kwargs):
            deadlines.append(kwargs.get("deadline"))
            if kwargs.get("cursor") is None:
                return ResolveResult(
                    ids=[traces[0][0]],
                    total_matching=1,
                    truncated=True,
                    continuation=next_page,
                )
            return ResolveResult(ids=[traces[1][0]], total_matching=2, truncated=False)

        with patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            side_effect=two_pages,
        ):
            response = auth_client.post(
                self.NEW_URL,
                {
                    "new_dataset_name": "Deadline Select All",
                    "project": str(observe_project.id),
                    "select_all": True,
                    "trace_ids": [],
                    "filters": [],
                    "mapping_config": self.MAPPING,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert len(deadlines) == 2
        assert isinstance(deadlines[0], ReadDeadline)
        assert deadlines[1] is deadlines[0]
        assert set(_dispatched_span_ids(mock_task)) == {
            root_id for _trace_id, root_id in traces
        }

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_request_deadline_exceeded_fails_closed_without_creating_dataset(
        self, mock_check_allowed, mock_task, auth_client, observe_project
    ):
        from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        with patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            side_effect=ReadDeadlineExceeded("read deadline exceeded"),
        ):
            response = auth_client.post(
                self.NEW_URL,
                {
                    "new_dataset_name": "Slow Select All",
                    "project": str(observe_project.id),
                    "select_all": True,
                    "trace_ids": [],
                    "filters": [],
                    "mapping_config": self.MAPPING,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(name="Slow Select All").exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_select_all_matching_nothing_creates_no_dataset(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        """A filtered select-all that resolves to 0 rows leaves no empty dataset."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        _seed_ch_traces(ch_seed, observe_project, 2)

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Empty Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "filters": [
                    _recent_window_filter(),
                    _filter("trace_id", "text", "equals", str(uuid.uuid4())),
                ],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "No rows match the selection" in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(name="Empty Select All").exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_incomplete_resolve_fails_closed_without_creating_dataset(
        self, mock_check_allowed, mock_task, auth_client, observe_project
    ):
        from model_hub.services.bulk_selection import BulkSelectionReadIncomplete

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        with patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            side_effect=BulkSelectionReadIncomplete("scan_budget_exceeded"),
        ):
            response = auth_client.post(
                self.NEW_URL,
                {
                    "new_dataset_name": "Unreadable Select All",
                    "project": str(observe_project.id),
                    "select_all": True,
                    "trace_ids": [],
                    "filters": [],
                    "mapping_config": self.MAPPING,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Unreadable Select All"
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_spans_tab_select_all_adds_exact_span_set(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        trace_id = str(uuid.uuid4())
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        child_ids = [f"ch_child_{i}_{uuid.uuid4().hex[:12]}" for i in range(3)]
        ch_seed(
            [ch_only_span_row(observe_project, trace_id, root_id)]
            + [
                ch_only_span_row(
                    observe_project, trace_id, child_id, parent_span_id=root_id
                )
                for child_id in child_ids
            ]
        )

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Span Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "span_ids": [child_ids[0]],
                "filters": [_recent_window_filter()],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        dispatched = _dispatched_span_ids(mock_task)
        assert len(dispatched) == 3
        assert set(dispatched) == {root_id, child_ids[1], child_ids[2]}

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_spans_tab_select_all_honours_time_window(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        """The span resolver applies the grid's window: old spans stay out."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        trace_id = str(uuid.uuid4())
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        child_ids = [f"ch_child_{i}_{uuid.uuid4().hex[:12]}" for i in range(2)]
        ch_seed(
            [ch_only_span_row(observe_project, trace_id, root_id)]
            + [
                ch_only_span_row(
                    observe_project, trace_id, child_id, parent_span_id=root_id
                )
                for child_id in child_ids
            ]
        )
        old_trace_id = str(uuid.uuid4())
        old_root_id = f"ch_old_root_{uuid.uuid4().hex[:12]}"
        old_rows = [
            ch_only_span_row(observe_project, old_trace_id, old_root_id),
            ch_only_span_row(
                observe_project,
                old_trace_id,
                f"ch_old_child_{uuid.uuid4().hex[:12]}",
                parent_span_id=old_root_id,
            ),
        ]
        for row in old_rows:
            for key in ("start_time", "end_time", "created_at", "updated_at"):
                row[key] = row[key] - timedelta(days=40)
        ch_seed(old_rows)

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Windowed Span Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "span_ids": [child_ids[0]],
                "filters": [_recent_window_filter()],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        dispatched = _dispatched_span_ids(mock_task)
        assert len(dispatched) == 2
        assert set(dispatched) == {root_id, child_ids[1]}

    @patch("tracer.views.dataset.process_spans_chunk_task")
    def test_existing_dataset_select_all_honours_filters(
        self,
        mock_task,
        auth_client,
        dataset,
        dataset_columns,
        observe_project,
        ch_seed,
    ):
        mock_task.delay.return_value = None
        traces = _seed_ch_traces(ch_seed, observe_project, 3)
        target_trace_id, target_root_id = traces[0]

        response = auth_client.post(
            self.EXISTING_URL,
            {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "filters": [
                    _recent_window_filter(),
                    _filter("trace_id", "text", "equals", target_trace_id),
                ],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _dispatched_span_ids(mock_task) == [target_root_id]

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_select_all_without_filters_keeps_legacy_project_scope(
        self, mock_check_allowed, mock_task, auth_client, observe_project, ch_seed
    ):
        """Old clients that send no ``filters`` keep the whole-project path."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        traces = _seed_ch_traces(ch_seed, observe_project, 3)

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Legacy Select All",
                "project": str(observe_project.id),
                "select_all": True,
                "trace_ids": [],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert set(_dispatched_span_ids(mock_task)) == {
            root_id for _trace_id, root_id in traces
        }

    @pytest.mark.parametrize("selection", ["trace_ids", "span_ids"])
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_select_all_without_filters_over_the_row_ceiling_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        ch_seed,
        monkeypatch,
        selection,
    ):
        import tracer.views.dataset as dataset_views

        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_PAGE_SIZE", 2)
        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_MAX_PAGES", 1)
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        _seed_ch_traces(ch_seed, observe_project, 3)

        response = auth_client.post(
            self.NEW_URL,
            {
                "new_dataset_name": "Too Large Legacy Select All",
                "project": str(observe_project.id),
                "select_all": True,
                selection: [],
                "mapping_config": self.MAPPING,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "too large to add at once" in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Too Large Legacy Select All"
        ).exists()

    @pytest.mark.parametrize(
        ("refusal", "message"),
        [
            ("code: 159, server response: private", "took too long to read"),
            (
                "code: 62, server response: private Max query size exceeded",
                "Too many rows are excluded",
            ),
        ],
        ids=["time-limit", "statement-size"],
    )
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_select_all_without_filters_that_cannot_be_read_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        refusal,
        message,
    ):
        """The read runs under the request wall, which the server enforces."""
        import tracer.views.dataset as dataset_views
        from tracer.services.clickhouse.application_read_policy import (
            _application_read_execution_cap_ms,
        )
        from tracer.services.clickhouse.v2.span_reader import CHSpanReader

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        caps = []

        def refuse(*_args, **_kwargs):
            caps.append(_application_read_execution_cap_ms.get())
            raise DatabaseError(f"Received ClickHouse exception, {refusal}")

        with patch.object(CHSpanReader, "root_ids_by_project", side_effect=refuse):
            response = auth_client.post(
                self.NEW_URL,
                {
                    "new_dataset_name": "Unreadable Select All",
                    "project": str(observe_project.id),
                    "select_all": True,
                    "trace_ids": [],
                    "mapping_config": self.MAPPING,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert message in str(response.json())
        assert "private" not in str(response.json())
        assert caps == [dataset_views._FILTERED_SELECT_ALL_WALL_MS]
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Unreadable Select All"
        ).exists()

    @pytest.mark.parametrize("selection", ["trace_ids", "span_ids"])
    @patch("tracer.views.dataset.get_reader")
    def test_named_rows_over_the_row_ceiling_are_refused_unread(
        self, mock_reader, auth_client, observe_project, monkeypatch, selection
    ):
        import tracer.views.dataset as dataset_views

        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_PAGE_SIZE", 2)
        monkeypatch.setattr(dataset_views, "_FILTERED_SELECT_ALL_MAX_PAGES", 1)
        named = {
            selection: [str(uuid.uuid4()) for _ in range(3)],
            "mapping_config": self.MAPPING,
        }

        responses = [
            auth_client.post(
                self.NEW_URL,
                {**named, "new_dataset_name": "Too Many Named Rows"},
                format="json",
            ),
            auth_client.post(
                self.EXISTING_URL,
                {**named, "dataset_id": str(uuid.uuid4())},
                format="json",
            ),
        ]

        for response in responses:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "too large to add at once" in str(response.json())
        mock_reader.assert_not_called()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestFilteredSelectAllInsertedRows:
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_new_dataset_gets_exactly_the_selected_row_count(
        self, mock_check_allowed, auth_client, observe_project, ch_seed
    ):
        """Seed 6 recent traces and 3 older ones, select all minus 2 under the
        grid's 7-day window: exactly 4 Rows land (the whole-project path
        would insert 7)."""
        from model_hub.models.develop_dataset import Row

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        traces = _seed_ch_traces(ch_seed, observe_project, 6, child_on_first=True)
        _seed_ch_traces(ch_seed, observe_project, 3, age=timedelta(days=40))
        deselected = [traces[4][0], traces[5][0]]

        with patch("tracer.views.dataset.process_spans_chunk_task") as mock_task:
            mock_task.delay.return_value = None
            response = auth_client.post(
                "/tracer/dataset/add_to_new_dataset/",
                {
                    "new_dataset_name": "Exact Row Count",
                    "project": str(observe_project.id),
                    "select_all": True,
                    "trace_ids": deselected,
                    "filters": [_recent_window_filter()],
                    "mapping_config": [
                        {
                            "col_name": "input",
                            "span_field": "input",
                            "data_type": "text",
                        }
                    ],
                },
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            dispatched_calls = [
                (call.args, call.kwargs) for call in mock_task.delay.call_args_list
            ]

        _run_dispatched(dispatched_calls)

        dataset_id = get_result(response)["dataset_id"]
        assert Row.objects.filter(dataset_id=dataset_id, deleted=False).count() == 4


# ---------------------------------------------------------------------------
# Sessions picked by id: each trace in them becomes one row (its root span),
# read inside the request's project only.
# ---------------------------------------------------------------------------


def ch_session_span_row(
    project, session_id, trace_id, span_id, *, parent_span_id="", seconds_ago=60
):
    """A CH-only span in ``session_id``, started ``seconds_ago`` seconds ago."""
    row = ch_only_span_row(project, trace_id, span_id, parent_span_id=parent_span_id)
    start = timezone.now() - timedelta(seconds=seconds_ago)
    row.update(
        trace_session_id=str(session_id),
        start_time=start,
        end_time=start + timedelta(seconds=1),
    )
    return row


@pytest.fixture
def sibling_project(db, organization, workspace):
    """A second project in the request's own workspace."""
    return Project.no_workspace_objects.create(
        name=f"Sibling Observe Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.mark.integration
@pytest.mark.api
class TestAddToNewDatasetBySessionAPI:
    """POST /tracer/dataset/add_to_new_dataset/ with ``session_ids``."""

    URL = "/tracer/dataset/add_to_new_dataset/"
    MAPPING = [{"col_name": "input", "span_field": "input", "data_type": "text"}]

    def _post(self, auth_client, name, **payload):
        return auth_client.post(
            self.URL,
            {"new_dataset_name": name, "mapping_config": self.MAPPING, **payload},
            format="json",
        )

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_session_ids_resolve_to_root_spans_in_the_project_only(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        observe_project,
        sibling_project,
        ch_seed,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        session_a, session_b = (str(uuid.uuid4()) for _ in range(2))
        trace_a1, trace_a2, trace_b, sibling_trace, child_only_trace = (
            str(uuid.uuid4()) for _ in range(5)
        )
        root_a1 = f"ch_sess_a1_{uuid.uuid4().hex[:12]}"
        second_root_a1 = f"ch_sess_a1b_{uuid.uuid4().hex[:12]}"
        root_a2 = f"ch_sess_a2_{uuid.uuid4().hex[:12]}"
        root_b = f"ch_sess_b_{uuid.uuid4().hex[:12]}"
        sibling_root = f"ch_sess_sib_{uuid.uuid4().hex[:12]}"
        ch_seed(
            [
                ch_session_span_row(
                    observe_project, session_a, trace_a1, root_a1, seconds_ago=90
                ),
                # A second parentless span in the same trace adds no row.
                ch_session_span_row(
                    observe_project,
                    session_a,
                    trace_a1,
                    second_root_a1,
                    seconds_ago=80,
                ),
                # A child span adds no row either.
                ch_session_span_row(
                    observe_project,
                    session_a,
                    trace_a1,
                    f"ch_sess_child_{uuid.uuid4().hex[:12]}",
                    parent_span_id=root_a1,
                    seconds_ago=85,
                ),
                ch_session_span_row(
                    observe_project, session_a, trace_a2, root_a2, seconds_ago=30
                ),
                # A trace whose only recorded span has a parent adds no row.
                ch_session_span_row(
                    observe_project,
                    session_a,
                    child_only_trace,
                    f"ch_sess_orphan_{uuid.uuid4().hex[:12]}",
                    parent_span_id=f"ch_missing_{uuid.uuid4().hex[:12]}",
                    seconds_ago=20,
                ),
                ch_session_span_row(
                    observe_project, session_b, trace_b, root_b, seconds_ago=60
                ),
                # The same session id in another project adds nothing.
                ch_session_span_row(
                    sibling_project,
                    session_a,
                    sibling_trace,
                    sibling_root,
                    seconds_ago=60,
                ),
            ]
        )

        response = self._post(
            auth_client,
            "Dataset From Sessions",
            project=str(observe_project.id),
            session_ids=[session_b, session_a],
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _dispatched_span_ids(mock_task) == [root_b, root_a1, root_a2]
        result = get_result(response)
        assert Dataset.no_workspace_objects.filter(id=result["dataset_id"]).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_a_mixed_project_selection_is_refused_whole(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        observe_project,
        sibling_project,
        ch_seed,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        own_session, sibling_session = (str(uuid.uuid4()) for _ in range(2))
        ch_seed(
            [
                ch_session_span_row(
                    observe_project,
                    own_session,
                    str(uuid.uuid4()),
                    f"ch_sess_own_{uuid.uuid4().hex[:12]}",
                ),
                ch_session_span_row(
                    sibling_project,
                    sibling_session,
                    str(uuid.uuid4()),
                    f"ch_sess_sib_{uuid.uuid4().hex[:12]}",
                ),
            ]
        )

        response = self._post(
            auth_client,
            "Mixed Project Sessions",
            project=str(observe_project.id),
            session_ids=[own_session, sibling_session],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Some selected sessions could not be found." in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Mixed Project Sessions", organization=organization
        ).exists()

    @pytest.mark.parametrize("by_alias", [False, True], ids=["by_id", "by_alias"])
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_a_deleted_session_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        observe_project,
        ch_seed,
        monkeypatch,
        by_alias,
    ):
        from tracer.models.trace_session import TraceSessionOverlay
        from tracer.services import analysis_retention

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        asked, canonical = (str(uuid.uuid4()) for _ in range(2))
        deleted = canonical if by_alias else asked
        if by_alias:
            # The asked id is a merged alias of the deleted session.
            monkeypatch.setattr(
                analysis_retention,
                "_session_aliases",
                lambda ids: {asked: canonical, canonical: canonical},
            )
        TraceSessionOverlay._base_manager.create(
            project_id=observe_project.id, trace_session_id=deleted, deleted=True
        )
        # Its root spans are still in ClickHouse.
        ch_seed(
            [
                ch_session_span_row(
                    observe_project,
                    asked,
                    str(uuid.uuid4()),
                    f"ch_sess_gone_{uuid.uuid4().hex[:12]}",
                )
            ]
        )

        response = self._post(
            auth_client,
            "Deleted Session Dataset",
            project=str(observe_project.id),
            session_ids=[asked],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Some selected sessions could not be found." in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Deleted Session Dataset", organization=organization
        ).exists()

    @pytest.mark.parametrize(
        "other_in_selection", [True, False], ids=["both_selected", "one_selected"]
    )
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_a_root_id_held_by_two_traces_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        observe_project,
        ch_seed,
        other_in_selection,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        session_a, session_b = (str(uuid.uuid4()) for _ in range(2))
        shared_root = f"ch_sess_shared_{uuid.uuid4().hex[:12]}"
        ch_seed(
            [
                ch_session_span_row(
                    observe_project, session_a, str(uuid.uuid4()), shared_root
                ),
                ch_session_span_row(
                    observe_project, session_b, str(uuid.uuid4()), shared_root
                ),
            ]
        )
        asked = [session_a, session_b] if other_in_selection else [session_a]

        response = self._post(
            auth_client,
            "Ambiguous Root Dataset",
            project=str(observe_project.id),
            session_ids=asked,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Some selected sessions could not be added." in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Ambiguous Root Dataset", organization=organization
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_another_projects_session_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        observe_project,
        sibling_project,
        ch_seed,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        sibling_session = str(uuid.uuid4())
        ch_seed(
            [
                ch_session_span_row(
                    sibling_project,
                    sibling_session,
                    str(uuid.uuid4()),
                    f"ch_sess_sib_{uuid.uuid4().hex[:12]}",
                )
            ]
        )

        response = self._post(
            auth_client,
            "Other Project Sessions",
            project=str(observe_project.id),
            session_ids=[sibling_session],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Some selected sessions could not be found." in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Other Project Sessions", organization=organization
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_another_workspaces_session_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        other_workspace,
        ch_seed,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        other_project, _, _ = create_observe_span_for_workspace(
            organization, other_workspace, suffix="session_guard"
        )
        other_session = str(uuid.uuid4())
        ch_seed(
            [
                ch_session_span_row(
                    other_project,
                    other_session,
                    str(uuid.uuid4()),
                    f"ch_sess_ws_{uuid.uuid4().hex[:12]}",
                )
            ]
        )

        response = self._post(
            auth_client,
            "Other Workspace Sessions",
            project=str(other_project.id),
            session_ids=[other_session],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert get_error_message("PROJECT_NOT_FOUND") in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Other Workspace Sessions", organization=organization
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset._root_span_ids_for_session_ids")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_session_ids_over_the_cap_are_refused(
        self,
        mock_check_allowed,
        mock_resolve,
        mock_task,
        auth_client,
        organization,
        observe_project,
    ):
        from tracer.serializers.dataset import MAX_DATASET_SESSION_IDS

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        too_many = [str(uuid.uuid4()) for _ in range(MAX_DATASET_SESSION_IDS + 1)]

        response = self._post(
            auth_client,
            "Too Many Sessions",
            project=str(observe_project.id),
            session_ids=too_many,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_resolve.assert_not_called()
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Too Many Sessions", organization=organization
        ).exists()

    @patch("tracer.views.dataset._FILTERED_SELECT_ALL_PAGE_SIZE", 2)
    @patch("tracer.views.dataset._FILTERED_SELECT_ALL_MAX_PAGES", 1)
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_sessions_over_the_row_ceiling_are_refused_before_reading_rows(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        observe_project,
        ch_seed,
    ):
        """A row ceiling of 2: two traces are added, three are refused, and the
        read asks ClickHouse for at most three trace ids, never span content."""
        from tracer.services.clickhouse.v2.span_reader import CHSpanReader

        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        at_limit, over_limit = (str(uuid.uuid4()) for _ in range(2))
        ch_seed(
            [
                ch_session_span_row(
                    observe_project,
                    session_id,
                    str(uuid.uuid4()),
                    f"ch_sess_cap_{uuid.uuid4().hex[:12]}",
                )
                for session_id, count in ((at_limit, 2), (over_limit, 3))
                for _ in range(count)
            ]
        )
        real_read = CHSpanReader.root_ids_by_session_ids
        limits = []

        def spy(reader, *args, **kwargs):
            limits.append(kwargs["limit"])
            return real_read(reader, *args, **kwargs)

        with (
            patch.object(CHSpanReader, "root_ids_by_session_ids", spy),
            patch.object(
                CHSpanReader,
                "roots_by_session_ids",
                side_effect=AssertionError("read span content"),
            ),
        ):
            fits = self._post(
                auth_client,
                "Session Rows At Ceiling",
                project=str(observe_project.id),
                session_ids=[at_limit],
            )
            too_many = self._post(
                auth_client,
                "Too Many Session Rows",
                project=str(observe_project.id),
                session_ids=[over_limit],
            )

        assert fits.status_code == status.HTTP_200_OK, fits.json()
        assert len(_dispatched_span_ids(mock_task)) == 2
        assert too_many.status_code == status.HTTP_400_BAD_REQUEST
        assert "too large to add at once" in str(too_many.json())
        assert limits == [3, 3]
        assert mock_task.delay.call_count == 1
        assert not Dataset.no_workspace_objects.filter(
            name="Too Many Session Rows", organization=organization
        ).exists()

    @patch("tracer.views.dataset._FILTERED_SELECT_ALL_WALL_MS", 1)
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_a_session_read_past_the_request_wall_is_refused(
        self,
        mock_check_allowed,
        mock_task,
        auth_client,
        organization,
        observe_project,
        ch_seed,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        session_id = str(uuid.uuid4())
        ch_seed(
            [
                ch_session_span_row(
                    observe_project,
                    session_id,
                    str(uuid.uuid4()),
                    f"ch_sess_wall_{uuid.uuid4().hex[:12]}",
                )
            ]
        )

        response = self._post(
            auth_client,
            "Slow Session Dataset",
            project=str(observe_project.id),
            session_ids=[session_id],
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "took too long" in str(response.json())
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Slow Session Dataset", organization=organization
        ).exists()

    @pytest.mark.parametrize(
        "extra,message",
        [
            ({"select_all": True}, "Session ids cannot be sent with select all."),
            (
                {"select_all": True, "session_ids": []},
                "Session ids cannot be sent with select all.",
            ),
            (
                {"trace_ids": ["6a3c3b1e-1d36-4d1c-9a49-0b3a3f8a6d10"]},
                "Send session ids without trace ids.",
            ),
        ],
        ids=[
            "with_select_all",
            "empty_with_select_all",
            "with_trace_ids",
        ],
    )
    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset._root_span_ids_for_session_ids")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_session_ids_refuse_conflicting_selections(
        self,
        mock_check_allowed,
        mock_resolve,
        mock_task,
        auth_client,
        organization,
        observe_project,
        extra,
        message,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        payload = {
            "project": str(observe_project.id),
            "session_ids": [str(uuid.uuid4())],
            **extra,
        }
        payload = {key: value for key, value in payload.items() if value is not None}

        response = self._post(auth_client, "Refused Sessions", **payload)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert message in str(response.json())
        mock_resolve.assert_not_called()
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Refused Sessions", organization=organization
        ).exists()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset._root_span_ids_for_session_ids")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_trace_and_span_paths_do_not_read_sessions(
        self,
        mock_check_allowed,
        mock_resolve,
        mock_task,
        auth_client,
        observe_project,
        ch_seed,
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        mock_task.delay.return_value = None
        trace_id = str(uuid.uuid4())
        root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        child_id = f"ch_child_{uuid.uuid4().hex[:12]}"
        ch_seed(
            [
                ch_only_span_row(observe_project, trace_id, root_id),
                ch_only_span_row(
                    observe_project, trace_id, child_id, parent_span_id=root_id
                ),
            ]
        )

        by_trace = self._post(
            auth_client,
            "Unchanged Trace Path",
            project=str(observe_project.id),
            trace_ids=[trace_id],
        )
        by_span = self._post(
            auth_client,
            "Unchanged Span Path",
            project=str(observe_project.id),
            span_ids=[child_id],
            session_ids=[],
        )

        assert by_trace.status_code == status.HTTP_200_OK, by_trace.json()
        assert by_span.status_code == status.HTTP_200_OK, by_span.json()
        assert [call.args[0] for call in mock_task.delay.call_args_list] == [
            [root_id],
            [child_id],
        ]
        mock_resolve.assert_not_called()

    @patch("tracer.views.dataset.process_spans_chunk_task")
    @patch("tracer.views.dataset.send_dataset_limit_alert")
    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_dataset_limit_still_answers_429(
        self,
        mock_check_allowed,
        mock_alert,
        mock_task,
        auth_client,
        organization,
        observe_project,
        ch_seed,
    ):
        mock_check_allowed.return_value = DatasetLimitCheck(
            DatasetLimitOutcome.LIMIT_REACHED, limit=3
        )
        session_id = str(uuid.uuid4())
        ch_seed(
            [
                ch_session_span_row(
                    observe_project,
                    session_id,
                    str(uuid.uuid4()),
                    f"ch_sess_lim_{uuid.uuid4().hex[:12]}",
                )
            ]
        )

        response = self._post(
            auth_client,
            "Limited Session Dataset",
            project=str(observe_project.id),
            session_ids=[session_id],
        )

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["message"] == get_error_message(
            "DATASET_CREATE_LIMIT_REACHED"
        )
        mock_alert.assert_called_once_with(organization, 3)
        mock_task.delay.assert_not_called()
        assert not Dataset.no_workspace_objects.filter(
            name="Limited Session Dataset", organization=organization
        ).exists()


class _FakeSessionReader:
    def __init__(self, roots, shared_span_ids=()):
        self.roots = roots
        self.shared_span_ids = set(shared_span_ids)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def root_ids_by_session_ids(self, session_ids, *, project_id, limit, deadline):
        self.calls.append((list(session_ids), project_id, limit))
        return self.roots

    def span_ids_in_several_traces(self, span_ids, *, project_id, deadline):
        return self.shared_span_ids & set(span_ids)


def _root(span_id, trace_id, session_id):
    return SimpleNamespace(id=span_id, trace_id=trace_id, trace_session_id=session_id)


class TestRootSpanIdsForSessionIds:
    """The session resolver's ordering, de-duplication and refusals."""

    @pytest.fixture(autouse=True)
    def _nothing_deleted(self, monkeypatch):
        monkeypatch.setattr(
            "tracer.services.analysis_retention.retained_spans",
            lambda project_id, spans: list(spans),
        )

    def test_one_row_per_trace_in_the_order_asked(self, monkeypatch):
        import tracer.views.dataset as dataset_views

        merged_a, merged_b, other = (str(uuid.uuid4()) for _ in range(3))
        project_id = uuid.uuid4()
        # A merged session comes back under each asked id of its group, and a
        # trace may hold more than one parentless span (earliest first).
        reader = _FakeSessionReader(
            [
                _root("r1", "t1", merged_a),
                _root("r1-late", "t1", merged_a),
                _root("r2", "t2", merged_a),
                _root("r1", "t1", merged_b),
                _root("r1-late", "t1", merged_b),
                _root("r2", "t2", merged_b),
                _root("r3", "t3", other),
            ]
        )
        monkeypatch.setattr(dataset_views, "get_reader", lambda: reader)

        span_ids = dataset_views._root_span_ids_for_session_ids(
            None,
            [uuid.UUID(other), uuid.UUID(merged_b), uuid.UUID(merged_a)],
            project_id=project_id,
        )

        assert span_ids == ["r3", "r1", "r2"]
        ceiling = (
            dataset_views._FILTERED_SELECT_ALL_PAGE_SIZE
            * dataset_views._FILTERED_SELECT_ALL_MAX_PAGES
        )
        assert reader.calls == [
            ([other, merged_b, merged_a], str(project_id), ceiling + 1),
        ]

    def test_a_session_with_no_root_is_refused(self, monkeypatch):
        import tracer.views.dataset as dataset_views

        found, missing = (str(uuid.uuid4()) for _ in range(2))
        reader = _FakeSessionReader([_root("r1", "t1", found)])
        monkeypatch.setattr(dataset_views, "get_reader", lambda: reader)

        with pytest.raises(ValueError, match="could not be found"):
            dataset_views._root_span_ids_for_session_ids(
                None, [found, missing], project_id=uuid.uuid4()
            )

    def test_a_root_id_shared_with_another_trace_is_refused(self, monkeypatch):
        import tracer.views.dataset as dataset_views

        session = str(uuid.uuid4())
        reader = _FakeSessionReader(
            [_root("r1", "t1", session), _root("r2", "t2", session)],
            shared_span_ids={"r2"},
        )
        monkeypatch.setattr(dataset_views, "get_reader", lambda: reader)

        with pytest.raises(ValueError, match="could not be added"):
            dataset_views._root_span_ids_for_session_ids(
                None, [session], project_id=uuid.uuid4()
            )

    def test_no_sessions_reads_nothing(self, monkeypatch):
        import tracer.views.dataset as dataset_views

        reader = _FakeSessionReader([])
        monkeypatch.setattr(dataset_views, "get_reader", lambda: reader)

        assert (
            dataset_views._root_span_ids_for_session_ids(None, [], project_id="p") == []
        )
        assert reader.calls == []


# ---------------------------------------------------------------------------
# The export worker copies only the records the exported row owns, and writes
# only while the scope the request authorized still holds.
# ---------------------------------------------------------------------------

NEW_DATASET_URL = "/tracer/dataset/add_to_new_dataset/"
EXISTING_DATASET_URL = "/tracer/dataset/add_to_existing_dataset/"
EXPORT_DENIED = "DatasetExportDenied"
INPUT_COLUMN = [{"col_name": "input", "span_field": "input", "data_type": "text"}]
CHILD_COLUMN = [
    {"col_name": "children", "span_field": "child_spans", "data_type": "text"},
]
METRIC_COLUMNS = [
    {"col_name": "evals", "span_field": "eval_metrics", "data_type": "text"},
    {"col_name": "labels", "span_field": "annotation_metrics", "data_type": "text"},
]


def _export_body(project, columns, **selection):
    return {
        "new_dataset_name": f"Export {uuid.uuid4().hex[:8]}",
        "project": str(project.id),
        "mapping_config": columns,
        **selection,
    }


def _dispatch_export(client, payload, url=NEW_DATASET_URL):
    """POST an export through the view. Returns the response and the
    ``(args, kwargs)`` of each chunk the view dispatched; the worker does not
    run."""
    with (
        patch("tracer.views.dataset.process_spans_chunk_task") as mock_task,
        patch(
            "tracer.views.dataset.check_if_dataset_creation_is_allowed",
            return_value=DATASET_LIMIT_ALLOWED,
        ),
    ):
        mock_task.delay.return_value = None
        response = client.post(url, payload, format="json")
    calls = mock_task.delay.call_args_list
    return response, [(call.args, call.kwargs) for call in calls]


def _cell_values(dataset_id):
    """``{column name: stored value}`` for every cell of the dataset."""
    from model_hub.models.develop_dataset import Cell

    return {
        cell.column.name: cell.value
        for cell in Cell.objects.filter(dataset_id=dataset_id).select_related("column")
    }


def _label_cells_by_row(dataset_id):
    """The stored ``labels`` cell of each row of the dataset, in row order."""
    from model_hub.models.develop_dataset import Cell

    cells = Cell.objects.filter(dataset_id=dataset_id, column__name="labels")
    values = cells.order_by("row__order").values_list("value", flat=True)
    return [json.loads(value) for value in values]


def _row_count(dataset_id):
    from model_hub.models.develop_dataset import Row

    return Row.objects.filter(dataset_id=dataset_id, deleted=False).count()


def _column_statuses(dataset_id):
    """``{column name: status}`` for every column of the dataset."""
    columns = Column.no_workspace_objects.filter(dataset_id=dataset_id)
    return dict(columns.values_list("name", "status"))


def _observe_project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"Observe Project {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _eval_config(project, eval_template):
    return CustomEvalConfig.objects.create(
        name=f"Groundedness {uuid.uuid4().hex[:8]}",
        project=project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )


def _eval_result(config, trace_id, span_id, score, eval_type_id="groundedness"):
    return EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=span_id,
        custom_eval_config=config,
        eval_type_id=eval_type_id,
        output_float=score,
    )


def _eval_cell(score):
    return {"score": score, "explanation": {}, "error": False, "error_message": None}


def _star_label(project, name="quality"):
    return AnnotationsLabels.objects.create(
        name=name,
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=project.organization,
        workspace=project.workspace,
        project=project,
    )


def _span_score(
    label, trace_id, span_id, value, *, project_id, annotator=None, organization=None
):
    return Score.no_workspace_objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span_id,
        trace_id=trace_id,
        label=label,
        value=value,
        annotator=annotator,
        organization=organization or label.organization,
        workspace=label.workspace,
        tracer_project_id=project_id,
    )


def _seed_trace_with_children(ch_seed, project, child_org_ids):
    """Seed one root and one child per organization tag in ``child_org_ids``
    (None seeds a child with no tag). Returns the trace id and child ids."""
    trace_id = str(uuid.uuid4())
    root_id = f"ch_root_{uuid.uuid4().hex[:12]}"
    rows = [ch_only_span_row(project, trace_id, root_id)]
    child_ids = []
    for org_id in child_org_ids:
        child_id = f"ch_child_{uuid.uuid4().hex[:12]}"
        child = ch_only_span_row(project, trace_id, child_id, parent_span_id=root_id)
        child["org_id"] = org_id
        rows.append(child)
        child_ids.append(child_id)
    ch_seed(rows)
    return trace_id, child_ids


def _organization_member(organization):
    """A Member of ``organization``, without the grant over every workspace."""
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return member


def _move_project_out(project, workspace, monkeypatch, refused_at):
    """Move ``project`` into ``workspace`` so the export's next chunk is
    refused: before the worker's first check (``before_the_read``), or while it
    reads the spans, so the check under the write lock refuses
    (``under_the_lock``)."""
    import tracer.tasks.dataset as dataset_tasks

    project_rows = Project.no_workspace_objects.filter(pk=project.pk)
    if refused_at == "before_the_read":
        project_rows.update(workspace=workspace)
        return
    read_span_rows = dataset_tasks._export_span_rows

    def read_then_move(*args, **kwargs):
        rows = read_span_rows(*args, **kwargs)
        project_rows.update(workspace=workspace)
        return rows

    monkeypatch.setattr(dataset_tasks, "_export_span_rows", read_then_move)


def _cell_count(dataset_id):
    from model_hub.models.develop_dataset import Cell

    return Cell.objects.filter(dataset_id=dataset_id).count()


def _column_ids():
    """The ids of every live column, read again on each call."""
    return set(Column.no_workspace_objects.values_list("id", flat=True))


def _quoted_table(model):
    return connection.ops.quote_name(model._meta.db_table)


def _reads(model):
    """Matches a SELECT whose FROM clause names ``model``'s table."""
    table = _quoted_table(model)
    return lambda sql: sql.lstrip().startswith("SELECT") and f"FROM {table}" in sql


def _locks(model):
    """Matches a SELECT on ``model``'s table that takes FOR NO KEY UPDATE."""
    reads = _reads(model)
    return lambda sql: reads(sql) and "FOR NO KEY UPDATE" in sql


def _inserts_into(model):
    table = _quoted_table(model)
    return lambda sql: f"INSERT INTO {table}" in sql


def _first_statement(statements, matches, *, after=None, before=None):
    """The index of the first captured statement that ``matches``, strictly
    between ``after`` and ``before`` when they are given; None when none does."""
    start = 0 if after is None else after + 1
    end = len(statements) if before is None else before
    return next(
        (index for index in range(start, end) if matches(statements[index])), None
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestExportCopiesOnlyTheRowsOwnMetrics:
    def test_records_of_another_organization_on_the_same_ids_are_left_out(
        self,
        auth_client,
        user,
        observe_project,
        eval_template,
        other_organization,
        other_user,
        ch_seed,
    ):
        """Another organization records an eval result and a score on the same
        trace and span ids, after the source's own. Only the source's own
        records are copied into the row's cells."""
        trace_id = str(uuid.uuid4())
        span_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        own_config = _eval_config(observe_project, eval_template)
        _eval_result(own_config, trace_id, span_id, 1.0)
        _span_score(
            _star_label(observe_project),
            trace_id,
            span_id,
            {"rating": 5},
            project_id=observe_project.id,
            annotator=user,
        )
        foreign_workspace = Workspace.objects.create(
            name=f"Foreign Workspace {uuid.uuid4().hex[:8]}",
            organization=other_organization,
            is_default=False,
            is_active=True,
            created_by=other_user,
        )
        foreign_project = _observe_project(other_organization, foreign_workspace)
        foreign_config = _eval_config(foreign_project, eval_template)
        _eval_result(foreign_config, trace_id, span_id, 0.0)
        _span_score(
            _star_label(foreign_project),
            trace_id,
            span_id,
            {"rating": 1},
            project_id=foreign_project.id,
        )

        payload = _export_body(observe_project, METRIC_COLUMNS, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        _run_dispatched(dispatched)

        cells = _cell_values(get_result(response)["dataset_id"])
        assert json.loads(cells["evals"]) == {"groundedness": _eval_cell(1.0)}
        assert json.loads(cells["labels"]) == {"quality": {"rating": 5}}

    def test_records_of_another_trace_or_project_on_the_same_span_are_left_out(
        self,
        auth_client,
        user,
        organization,
        workspace,
        observe_project,
        eval_template,
        ch_seed,
    ):
        """A time-filtered select-all exports a root span whose id another trace
        of the project and a sibling project also hold. Their later records, a
        result with no eval config and no linked Trace row, and a score with no
        project are left out.
        With the child spans mapped as well, the one persisted row's cells hold
        only its own records and its own child."""
        trace_id = str(uuid.uuid4())
        span_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        child_id = f"ch_child_{uuid.uuid4().hex[:12]}"
        ch_seed(
            [
                ch_only_span_row(observe_project, trace_id, span_id),
                ch_only_span_row(
                    observe_project, trace_id, child_id, parent_span_id=span_id
                ),
            ]
        )
        other_trace_id = str(uuid.uuid4())
        sibling = _observe_project(organization, workspace)
        config = _eval_config(observe_project, eval_template)
        label = _star_label(observe_project)
        _eval_result(config, trace_id, span_id, 1.0)
        _span_score(
            label,
            trace_id,
            span_id,
            {"rating": 5},
            project_id=observe_project.id,
            annotator=user,
        )
        # Recorded later, so each would replace the row's own value.
        _eval_result(config, other_trace_id, span_id, 0.0)
        _span_score(
            label,
            other_trace_id,
            span_id,
            {"rating": 1},
            project_id=observe_project.id,
        )
        _eval_result(_eval_config(sibling, eval_template), trace_id, span_id, 0.0)
        _span_score(
            _star_label(sibling),
            trace_id,
            span_id,
            {"rating": 1},
            project_id=sibling.id,
        )
        # No owner evidence: a result with no eval config whose trace id has no
        # Trace row, and a score with no project.
        _eval_result(None, trace_id, span_id, 0.5, eval_type_id="legacy_check")
        _span_score(
            _star_label(observe_project, name="legacy"),
            trace_id,
            span_id,
            {"rating": 3},
            project_id=None,
        )

        payload = _export_body(
            observe_project,
            METRIC_COLUMNS + CHILD_COLUMN,
            select_all=True,
            trace_ids=[],
            filters=[_recent_window_filter()],
        )
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        _run_dispatched(dispatched)

        dataset_id = get_result(response)["dataset_id"]
        assert _row_count(dataset_id) == 1
        cells = _cell_values(dataset_id)
        assert json.loads(cells["evals"]) == {"groundedness": _eval_cell(1.0)}
        assert json.loads(cells["labels"]) == {"quality": {"rating": 5}}
        assert [child["id"] for child in json.loads(cells["children"])] == [child_id]

    def test_a_traceless_score_is_copied_only_from_the_exports_org_and_project(
        self,
        auth_client,
        user,
        organization,
        workspace,
        observe_project,
        other_organization,
        ch_seed,
    ):
        """A score that records no trace is copied to the row whose span id one
        live trace of the project holds. Later ones recorded under another
        organization (in the same workspace), another project or no project
        are left out."""
        trace_id = str(uuid.uuid4())
        span_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        label = _star_label(observe_project)
        _span_score(
            label,
            None,
            span_id,
            {"rating": 4},
            project_id=observe_project.id,
            annotator=user,
        )
        # Recorded later, so each would replace the row's own value.
        _span_score(
            label,
            None,
            span_id,
            {"rating": 1},
            project_id=observe_project.id,
            organization=other_organization,
        )
        sibling = _observe_project(organization, workspace)
        _span_score(
            _star_label(sibling), None, span_id, {"rating": 1}, project_id=sibling.id
        )
        _span_score(
            _star_label(observe_project, name="legacy"),
            None,
            span_id,
            {"rating": 3},
            project_id=None,
        )

        payload = _export_body(observe_project, METRIC_COLUMNS, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        _run_dispatched(dispatched)

        cells = _cell_values(get_result(response)["dataset_id"])
        assert json.loads(cells["labels"]) == {"quality": {"rating": 4}}

    def test_a_traceless_score_is_left_out_once_two_traces_hold_its_span(
        self, auth_client, user, observe_project, ch_seed
    ):
        """A score that records no trace is copied while one live trace of the
        project holds its span id. Once a second trace of the project holds
        that span id too, the same chunk, which still exports one row for it,
        leaves the score out."""
        trace_id = str(uuid.uuid4())
        span_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        _span_score(
            _star_label(observe_project),
            None,
            span_id,
            {"rating": 4},
            project_id=observe_project.id,
            annotator=user,
        )
        payload = _export_body(observe_project, METRIC_COLUMNS, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        _run_dispatched(dispatched)

        ch_seed([ch_only_span_row(observe_project, str(uuid.uuid4()), span_id)])
        _run_dispatched(dispatched)

        assert _label_cells_by_row(dataset_id) == [{"quality": {"rating": 4}}, {}]

    @pytest.mark.parametrize(
        "linked_trace_in",
        ["the_project", "another_project", "another_organization", "no_trace_row"],
    )
    def test_a_result_without_an_eval_config_is_owned_through_its_linked_trace(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        eval_template,
        other_organization,
        other_user,
        ch_seed,
        linked_trace_in,
    ):
        """A result with no eval config, on the row's trace and span ids, is
        copied when the Trace row it links to is in the exported project and
        organization. It is left out when that Trace row is in another project
        or organization, or when its trace id has no Trace row."""
        trace_id = str(uuid.uuid4())
        span_id = f"ch_root_{uuid.uuid4().hex[:12]}"
        ch_seed([ch_only_span_row(observe_project, trace_id, span_id)])
        owner = None
        if linked_trace_in == "the_project":
            owner = observe_project
        elif linked_trace_in == "another_project":
            owner = _observe_project(organization, workspace)
        elif linked_trace_in == "another_organization":
            foreign_workspace = Workspace.objects.create(
                name=f"Foreign Workspace {uuid.uuid4().hex[:8]}",
                organization=other_organization,
                is_default=False,
                is_active=True,
                created_by=other_user,
            )
            owner = _observe_project(other_organization, foreign_workspace)
        if owner is not None:
            Trace.no_workspace_objects.create(id=uuid.UUID(trace_id), project=owner)
        config = _eval_config(observe_project, eval_template)
        _eval_result(config, trace_id, span_id, 1.0)
        _eval_result(None, trace_id, span_id, 0.5, eval_type_id="imported")

        payload = _export_body(observe_project, METRIC_COLUMNS, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        _run_dispatched(dispatched)

        expected = {"groundedness": _eval_cell(1.0)}
        if linked_trace_in == "the_project":
            expected["imported"] = _eval_cell(0.5)
        cells = _cell_values(get_result(response)["dataset_id"])
        assert json.loads(cells["evals"]) == expected


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestExportChildSpansBelongToTheSourceOrganization:
    def test_a_child_tagged_with_another_organization_fails_the_chunk(
        self, auth_client, observe_project, other_organization, ch_seed
    ):
        """Children with no organization tag or the source's own are copied. A
        child tagged with another organization fails the chunk: no row is
        written for it."""
        from tracer.services.clickhouse.v2.span_reader import ConflictingSpanOwnerError

        own_org_id = str(observe_project.organization_id)
        kept_trace, kept_children = _seed_trace_with_children(
            ch_seed, observe_project, [None, own_org_id]
        )
        bad_trace, _ = _seed_trace_with_children(
            ch_seed, observe_project, [str(other_organization.id)]
        )

        payload = _export_body(observe_project, CHILD_COLUMN, trace_ids=[kept_trace])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        _run_dispatched(dispatched)
        cells = _cell_values(get_result(response)["dataset_id"])
        copied = json.loads(cells["children"])
        assert {child["id"] for child in copied} == set(kept_children)

        payload = _export_body(observe_project, CHILD_COLUMN, trace_ids=[bad_trace])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        from temporalio.exceptions import ApplicationError

        from tracer.services.dataset_export_scope import DENIED_ERROR_TYPE

        with pytest.raises(ApplicationError) as exc_info:
            _run_dispatched(dispatched)
        assert exc_info.value.type == DENIED_ERROR_TYPE
        assert exc_info.value.non_retryable is True
        assert exc_info.value.details[0]["reason"] == "conflicting_span_owner"
        assert isinstance(exc_info.value.__cause__, ConflictingSpanOwnerError)
        assert _row_count(get_result(response)["dataset_id"]) == 0


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestExportRechecksItsScopeWhenTheWorkerRuns:
    @pytest.mark.parametrize("moved", ["project", "dataset"])
    def test_rows_stop_once_the_source_or_target_leaves_the_workspace(
        self, auth_client, observe_project, other_workspace, ch_seed, moved
    ):
        """The same queued chunk writes while its project and dataset are in the
        request's workspace (a row with no workspace counts, by the default
        workspace's rule) and writes nothing once either has moved out."""
        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        if moved == "project":
            moving = Project.no_workspace_objects.filter(pk=observe_project.pk)
        else:
            moving = Dataset.no_workspace_objects.filter(pk=dataset_id)

        moving.update(workspace=None)
        _run_dispatched(dispatched)
        assert _row_count(dataset_id) == 1

        moving.update(workspace=other_workspace)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert _row_count(dataset_id) == 1

    def test_rows_stop_once_the_actor_leaves_the_organization(
        self, auth_client, user, observe_project, ch_seed
    ):
        """The same queued chunk writes while its actor is an active member and
        writes nothing once the actor's membership is removed."""
        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        _run_dispatched(dispatched)
        assert _row_count(dataset_id) == 1

        membership = OrganizationMembership.no_workspace_objects.filter(user=user)
        membership.update(is_active=False)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert _row_count(dataset_id) == 1

    def test_a_members_rows_stop_once_the_workspace_membership_ends(
        self, organization, workspace, observe_project, ch_seed
    ):
        """A Member writes through their membership of the workspace. Once that
        membership ends, the same queued chunk writes nothing."""
        member = _organization_member(organization)
        WorkspaceMembership.no_workspace_objects.create(
            user=member,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
        member_client = WorkspaceAwareAPIClient()
        member_client.force_authenticate(user=member)
        member_client.set_workspace(workspace)
        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(member_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        _run_dispatched(dispatched)
        assert _row_count(dataset_id) == 1

        memberships = WorkspaceMembership.no_workspace_objects.filter(user=member)
        memberships.update(is_active=False)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert _row_count(dataset_id) == 1

    def test_a_move_during_the_span_read_is_refused_under_the_write_lock(
        self, auth_client, observe_project, other_workspace, ch_seed, monkeypatch
    ):
        """The project leaves the workspace while the worker reads its spans.
        The check made with the dataset and project rows locked refuses."""
        import tracer.tasks.dataset as dataset_tasks

        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        project_rows = Project.no_workspace_objects.filter(pk=observe_project.pk)
        read_span_rows = dataset_tasks._export_span_rows

        def read_then_move(*args, **kwargs):
            rows = read_span_rows(*args, **kwargs)
            project_rows.update(workspace=other_workspace)
            return rows

        monkeypatch.setattr(dataset_tasks, "_export_span_rows", read_then_move)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert _row_count(get_result(response)["dataset_id"]) == 0

    def test_the_write_locks_the_dataset_then_the_project_before_its_check(
        self, auth_client, observe_project, ch_seed
    ):
        """Before a chunk writes, it takes FOR NO KEY UPDATE on the dataset row
        and then on the project row. The scope check that guards the write reads
        the organization, the dataset and the project after both locks, and the
        rows and cells are inserted after that check."""
        from model_hub.models.develop_dataset import Cell, Row

        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert len(dispatched) == 1
        dataset_id = get_result(response)["dataset_id"]

        with CaptureQueriesContext(connection) as queries:
            _run_dispatched(dispatched)
        assert _row_count(dataset_id) == 1
        statements = [query["sql"] or "" for query in queries]

        dataset_lock = _first_statement(statements, _locks(Dataset))
        assert dataset_lock is not None, "the dataset row is not locked"
        project_lock = _first_statement(statements, _locks(Project))
        assert project_lock is not None, "the project row is not locked"
        assert dataset_lock < project_lock, "the project row is locked first"
        row_insert = _first_statement(statements, _inserts_into(Row))
        assert row_insert is not None, "no row is inserted"
        cell_insert = _first_statement(statements, _inserts_into(Cell))
        assert cell_insert is not None, "no cell is inserted"
        assert project_lock < row_insert, "rows are inserted before the locks"
        assert project_lock < cell_insert, "cells are inserted before the locks"
        for model in (Organization, Dataset, Project):
            check = _first_statement(
                statements, _reads(model), after=project_lock, before=row_insert
            )
            assert check is not None, (
                f"the {model.__name__} is not checked between the locks and "
                "the row insert"
            )

    @pytest.mark.parametrize("refused_at", ["before_the_read", "under_the_lock"])
    def test_a_refused_chunk_marks_its_columns_failed_and_writes_no_rows(
        self,
        auth_client,
        observe_project,
        other_workspace,
        ch_seed,
        monkeypatch,
        refused_at,
    ):
        """A refused chunk into a new dataset writes no row or cell, the columns
        it created show the Failed status, and the job's failure records the
        refusal with the dataset and the columns marked. That holds for a
        refusal before the span read and for one under the write lock, whose
        transaction rolls back."""
        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        columns = INPUT_COLUMN + METRIC_COLUMNS
        payload = _export_body(observe_project, columns, trace_ids=[trace_id])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        names = [column["col_name"] for column in columns]
        completed = dict.fromkeys(names, StatusType.COMPLETED.value)
        assert _column_statuses(dataset_id) == completed

        _move_project_out(observe_project, other_workspace, monkeypatch, refused_at)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert refused.value.non_retryable is True
        assert refused.value.details == (
            {
                "reason": "project_out_of_scope",
                "dataset_id": dataset_id,
                "columns_marked_failed": len(names),
            },
        )
        assert _row_count(dataset_id) == 0
        assert _cell_count(dataset_id) == 0
        failed = dict.fromkeys(names, StatusType.FAILED.value)
        assert _column_statuses(dataset_id) == failed

    @pytest.mark.parametrize("refused_at", ["before_the_read", "under_the_lock"])
    @pytest.mark.parametrize("creates_a_column", [False, True])
    def test_a_refused_chunk_into_an_existing_dataset_keeps_columns_that_hold_rows(
        self,
        auth_client,
        observe_project,
        other_workspace,
        ch_seed,
        monkeypatch,
        refused_at,
        creates_a_column,
    ):
        """An earlier export filled the dataset's input column. A later export
        that maps that column is refused: it writes no row or cell, the input
        column keeps its Completed status, and the job's failure records the
        refusal, the dataset and how many columns were marked. A column the
        refused export created holds no rows, so it alone shows Failed."""
        earlier, later = _seed_ch_traces(ch_seed, observe_project, 2)
        payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[earlier[0]])
        response, dispatched = _dispatch_export(auth_client, payload)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        _run_dispatched(dispatched)
        assert _row_count(dataset_id) == 1
        assert _cell_count(dataset_id) == 1
        earlier_cells = _cell_values(dataset_id)

        payload = {
            "dataset_id": dataset_id,
            "project": str(observe_project.id),
            "trace_ids": [later[0]],
            "mapping_config": [{"col_name": "input", "span_field": "input"}],
        }
        expected = {"input": StatusType.COMPLETED.value}
        if creates_a_column:
            payload["new_mapping_config"] = [
                {"col_name": "output", "span_field": "output", "data_type": "text"},
            ]
            expected["output"] = StatusType.FAILED.value
        response, dispatched = _dispatch_export(
            auth_client, payload, EXISTING_DATASET_URL
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        _move_project_out(observe_project, other_workspace, monkeypatch, refused_at)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert refused.value.non_retryable is True
        assert refused.value.details == (
            {
                "reason": "project_out_of_scope",
                "dataset_id": dataset_id,
                "columns_marked_failed": int(creates_a_column),
            },
        )
        assert _row_count(dataset_id) == 1
        assert _cell_count(dataset_id) == 1
        assert _cell_values(dataset_id) == earlier_cells
        assert _column_statuses(dataset_id) == expected

    @pytest.mark.parametrize("route", ["new", "existing"])
    def test_a_chunk_without_the_requests_scope_writes_nothing(
        self,
        auth_client,
        user,
        workspace,
        dataset,
        dataset_columns,
        observe_project,
        ch_seed,
        route,
    ):
        """Both export routes dispatch the request's scope with every chunk, as
        a keyword after the five positional arguments. A chunk without it, as
        dispatched before the scope existed, is refused: it writes nothing, no
        scope is derived from the dataset, and the column it maps shows Failed.
        The same chunk with its scope writes."""
        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]
        if route == "new":
            url = NEW_DATASET_URL
            payload = _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
        else:
            url = EXISTING_DATASET_URL
            payload = {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "trace_ids": [trace_id],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
            }
        response, dispatched = _dispatch_export(auth_client, payload, url)
        assert response.status_code == status.HTTP_200_OK, response.json()
        dataset_id = get_result(response)["dataset_id"]
        ((args, kwargs),) = dispatched
        assert len(args) == 5
        assert kwargs == {
            "scope": {
                "v": 1,
                "organization_id": str(workspace.organization_id),
                "workspace_id": str(workspace.id),
                "org_wide": False,
                "user_id": str(user.id),
            }
        }

        with pytest.raises(ApplicationError) as refused:
            _run_dispatched([(args, {})])
        assert refused.value.type == EXPORT_DENIED
        assert _row_count(dataset_id) == 0
        assert _column_statuses(dataset_id)["input"] == StatusType.FAILED.value
        # The scope is never taken from a sixth positional argument.
        with pytest.raises(TypeError):
            _run_dispatched([((*args, kwargs["scope"]), {})])
        assert _row_count(dataset_id) == 0

        _run_dispatched([(args, kwargs)])
        assert _row_count(dataset_id) == 1

    @pytest.mark.parametrize("route", ["new", "existing"])
    def test_without_a_workspace_only_the_organization_wide_grant_exports(
        self,
        user,
        organization,
        dataset,
        dataset_columns,
        observe_project,
        other_workspace,
        ch_seed,
        monkeypatch,
        route,
    ):
        """On both export routes, a request that resolved no workspace exports
        only for an organization Admin or Owner, across workspaces; a Member is
        refused before anything is created or dispatched. The worker re-checks
        the grant: once the Owner is demoted, the same chunk writes nothing."""
        initial = APIView.initial

        def initial_without_workspace(view, request, *args, **kwargs):
            request.organization = organization
            request.workspace = None
            return initial(view, request, *args, **kwargs)

        monkeypatch.setattr(APIView, "initial", initial_without_workspace)
        project_rows = Project.no_workspace_objects.filter(pk=observe_project.pk)
        project_rows.update(workspace=other_workspace)
        trace_id, _root_id = _seed_ch_traces(ch_seed, observe_project, 1)[0]

        def export_payload():
            if route == "new":
                return _export_body(observe_project, INPUT_COLUMN, trace_ids=[trace_id])
            # Maps the dataset's input column and adds a new one.
            return {
                "dataset_id": str(dataset.id),
                "project": str(observe_project.id),
                "trace_ids": [trace_id],
                "mapping_config": [{"col_name": "input", "span_field": "input"}],
                "new_mapping_config": [
                    {"col_name": "copy", "span_field": "output", "data_type": "text"},
                ],
            }

        url = NEW_DATASET_URL if route == "new" else EXISTING_DATASET_URL
        columns_before = _column_ids()
        member_client = WorkspaceAwareAPIClient()
        member_client.force_authenticate(user=_organization_member(organization))
        payload = export_payload()
        response, dispatched = _dispatch_export(member_client, payload, url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert dispatched == []
        assert _column_ids() == columns_before
        if route == "new":
            name = payload["new_dataset_name"]
            assert not Dataset.no_workspace_objects.filter(name=name).exists()

        owner_client = WorkspaceAwareAPIClient()
        owner_client.force_authenticate(user=user)
        response, dispatched = _dispatch_export(owner_client, export_payload(), url)
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert dispatched[0][1]["scope"]["org_wide"] is True
        # The same request from the Owner creates columns.
        assert _column_ids() - columns_before
        dataset_id = get_result(response)["dataset_id"]
        _run_dispatched(dispatched)
        assert _row_count(dataset_id) == 1

        membership = OrganizationMembership.no_workspace_objects.filter(user=user)
        membership.update(level=Level.MEMBER)
        with pytest.raises(ApplicationError) as refused:
            _run_dispatched(dispatched)
        assert refused.value.type == EXPORT_DENIED
        assert _row_count(dataset_id) == 1


# ---------------------------------------------------------------------------
# A session copy run through the worker: the cells hold the source project's
# content and metrics only.
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
class TestSessionDatasetCells:
    URL = "/tracer/dataset/add_to_new_dataset/"

    def _copy(self, auth_client, project, session_id, name, mapping):
        """Post the session, run the dispatched chunks as the worker gets
        them (with the request's scope), and return ``{column name: cell
        value}`` of the one row."""
        from model_hub.models.develop_dataset import Cell

        with patch("tracer.views.dataset.process_spans_chunk_task") as mock_task:
            mock_task.delay.return_value = None
            response = auth_client.post(
                self.URL,
                {
                    "new_dataset_name": name,
                    "project": str(project.id),
                    "session_ids": [session_id],
                    "mapping_config": mapping,
                },
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            dispatched_calls = [
                (call.args, call.kwargs) for call in mock_task.delay.call_args_list
            ]
        _run_dispatched(dispatched_calls)
        dataset_id = get_result(response)["dataset_id"]
        return {
            cell.column.name: cell.value
            for cell in Cell.objects.filter(dataset_id=dataset_id).select_related(
                "column"
            )
        }

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_metrics_come_from_the_source_project_only(
        self,
        mock_check_allowed,
        auth_client,
        organization,
        workspace,
        observe_project,
        sibling_project,
        eval_template,
        ch_seed,
    ):
        """The sibling project holds a span with the same id, and its eval
        result and scores under the same names are newer: the copy keeps the
        source project's values. Both eval results name the row's trace, so
        only the eval config's project tells them apart. A score with no
        project stamp is left out, even when its label is the project's."""
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        session_id = str(uuid.uuid4())
        trace_id = str(uuid.uuid4())
        shared_span = f"ch_sess_metric_{uuid.uuid4().hex[:12]}"
        ch_seed(
            [
                ch_session_span_row(observe_project, session_id, trace_id, shared_span),
                ch_session_span_row(
                    sibling_project, str(uuid.uuid4()), str(uuid.uuid4()), shared_span
                ),
            ]
        )
        now = timezone.now()
        for project, passed, rating, offset in (
            (observe_project, True, 5, 0),
            (sibling_project, False, 1, 60),
        ):
            stamp = now + timedelta(seconds=offset)
            config = CustomEvalConfig.objects.create(
                name=f"Groundedness {uuid.uuid4().hex[:6]}",
                project=project,
                eval_template=eval_template,
            )
            log = EvalLogger.objects.create(
                trace_id=trace_id,
                observation_span_id=shared_span,
                custom_eval_config=config,
                eval_type_id="groundedness",
                output_bool=passed,
            )
            EvalLogger._base_manager.filter(pk=log.pk).update(created_at=stamp)
            for label_name, tracer_project_id in (
                ("quality", project.id),
                ("clarity", None),
            ):
                label = AnnotationsLabels.objects.create(
                    name=label_name,
                    type=AnnotationTypeChoices.STAR.value,
                    settings={"no_of_stars": 5},
                    organization=organization,
                    workspace=workspace,
                    project=project,
                )
                score = Score.objects.create(
                    source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
                    observation_span_id=shared_span,
                    label=label,
                    value={"rating": rating},
                    organization=organization,
                    workspace=workspace,
                    tracer_project_id=tracer_project_id,
                )
                Score._base_manager.filter(pk=score.pk).update(created_at=stamp)

        cells = self._copy(
            auth_client,
            observe_project,
            session_id,
            "Session Metrics Dataset",
            [
                {"col_name": "input", "span_field": "input", "data_type": "text"},
                {
                    "col_name": "evals",
                    "span_field": "eval_metrics",
                    "data_type": "text",
                },
                {
                    "col_name": "scores",
                    "span_field": "annotation_metrics",
                    "data_type": "text",
                },
            ],
        )

        assert "hello" in cells["input"]
        assert json.loads(cells["evals"])["groundedness"]["score"] is True
        assert json.loads(cells["scores"]) == {"quality": {"rating": 5}}

    def test_a_chunk_with_no_source_project_is_refused(
        self,
        user,
        organization,
        workspace,
        dataset,
    ):
        """A chunk with no source project (formerly an org-wide copy) is
        refused before it reads: it writes no cell."""
        from model_hub.models.develop_dataset import Cell
        from tfc.middleware.workspace_context import clear_workspace_context
        from tracer.services.dataset_export_scope import export_scope
        from tracer.tasks.dataset import process_spans_chunk_task

        shared_span = f"ch_org_metric_{uuid.uuid4().hex[:12]}"

        column_map = []
        for name, span_field in (
            ("input", "input"),
            ("evals", "eval_metrics"),
            ("scores", "annotation_metrics"),
        ):
            column = Column.objects.create(
                id=uuid.uuid4(),
                name=name,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.OTHERS.value,
                dataset=dataset,
            )
            column_map.append(
                {
                    "column_id": str(column.id),
                    "column_name": name,
                    "span_field": span_field,
                }
            )

        # The worker runs outside any request's workspace, with no project.
        clear_workspace_context()
        with pytest.raises(ApplicationError) as refused:
            process_spans_chunk_task.run_sync(
                [shared_span],
                str(dataset.id),
                column_map,
                None,
                str(organization.id),
                scope=export_scope(organization, workspace, user),
            )

        assert refused.value.type == EXPORT_DENIED
        assert refused.value.details[0]["reason"] == "missing_target"
        assert not Cell.objects.filter(dataset_id=dataset.id).exists()

    @patch("tracer.views.dataset.check_if_dataset_creation_is_allowed")
    def test_a_collector_root_with_no_org_id_is_copied(
        self, mock_check_allowed, auth_client, observe_project, ch_seed
    ):
        mock_check_allowed.return_value = DATASET_LIMIT_ALLOWED
        session_id = str(uuid.uuid4())
        row = ch_session_span_row(
            observe_project,
            session_id,
            str(uuid.uuid4()),
            f"ch_sess_noorg_{uuid.uuid4().hex[:12]}",
        )
        row["org_id"] = None
        ch_seed([row])

        cells = self._copy(
            auth_client,
            observe_project,
            session_id,
            "Collector Session Dataset",
            [{"col_name": "input", "span_field": "input", "data_type": "text"}],
        )

        assert "hello" in cells["input"]
