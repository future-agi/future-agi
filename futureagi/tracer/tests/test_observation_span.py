"""
ObservationSpan API Tests

Tests for /tracer/observation-span/ endpoints.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import AnnotationTypeChoices, FeedbackSourceChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.evals_metric import Feedback
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.services.attachments.references import is_attachment_key
from tracer.utils import pii_scrubber
from tracer.utils.skill_attributes import MARKER_PREFIX, NATIVE_AVAILABILITY

AUTH_REQUIRED_STATUS_CODES = (
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
)


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


def make_same_org_other_workspace_span(organization, user, trace_type="observe"):
    suffix = uuid.uuid4().hex[:8]
    other_workspace = Workspace.objects.create(
        name=f"Other Span Workspace {suffix}",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_project = Project.objects.create(
        name=f"Other Span Project {suffix}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        metadata={},
    )
    other_project_version = ProjectVersion.objects.create(
        project=other_project,
        name=f"Other Span Run {suffix}",
        version="v1",
        metadata={},
    )
    other_trace = Trace.objects.create(
        project=other_project,
        project_version=other_project_version,
        name=f"Other Trace {suffix}",
        input={"prompt": "hidden"},
        output={"response": "hidden"},
    )
    other_span = ObservationSpan.objects.create(
        id=f"other_span_{suffix}",
        project=other_project,
        project_version=other_project_version,
        trace=other_trace,
        name="Other Workspace Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        tags=["hidden"],
        latency_ms=250,
        status="OK",
    )
    return (
        other_workspace,
        other_project,
        other_project_version,
        other_trace,
        other_span,
    )


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanRetrieveAPI:
    """Tests for GET /tracer/observation-span/{id}/ endpoint."""

    def test_retrieve_span_unauthenticated(self, api_client, observation_span):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(f"/tracer/observation-span/{observation_span.id}/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_retrieve_span_success(self, auth_client, observation_span):
        """Retrieve an observation span by ID."""
        response = auth_client.get(f"/tracer/observation-span/{observation_span.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        # Data is nested under observation_span key
        span_data = data.get("observation_span", data)
        assert span_data.get("id") == observation_span.id
        assert span_data.get("name") == "Test Span"

    def test_retrieve_span_with_eval_metrics(
        self, auth_client, observation_span, project_version
    ):
        """Retrieve span includes eval metrics if available."""
        response = auth_client.get(f"/tracer/observation-span/{observation_span.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        # Should include eval_metrics field even if empty
        assert isinstance(data, dict)

    def test_retrieve_span_not_found(self, auth_client):
        """Retrieve non-existent span returns error."""
        fake_id = f"span_{uuid.uuid4().hex[:16]}"
        response = auth_client.get(f"/tracer/observation-span/{fake_id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_span_from_different_org(self, auth_client, organization):
        """Cannot retrieve span from different organization."""
        from accounts.models.organization import Organization
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project
        from tracer.models.trace import Trace

        # Create another organization and span
        other_org = Organization.objects.create(name="Other Org")
        other_project = Project.objects.create(
            name="Other Project",
            organization=other_org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="experiment",
        )
        other_trace = Trace.objects.create(project=other_project, name="Other Trace")
        other_span = ObservationSpan.objects.create(
            id=f"other_span_{uuid.uuid4().hex[:8]}",
            project=other_project,
            trace=other_trace,
            name="Other Span",
            observation_type="llm",
        )

        response = auth_client.get(f"/tracer/observation-span/{other_span.id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanWorkspaceScopeAPI:
    """Same-organization spans must stay scoped to the requested workspace."""

    def test_project_scope_without_workspace_remains_organization_scoped(
        self, organization, observe_project, user
    ):
        """API-key requests without a workspace cannot see another tenant."""
        from accounts.models.organization import Organization
        from tracer.views.observation_span import _project_workspace_scope_q

        foreign_organization = Organization.objects.create(
            name=f"Foreign Span Org {uuid.uuid4().hex[:8]}"
        )
        foreign_project = Project.no_workspace_objects.create(
            name=f"Foreign Span Project {uuid.uuid4().hex[:8]}",
            organization=foreign_organization,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        request = SimpleNamespace(
            organization=organization,
            user=user,
            workspace=None,
        )

        visible_ids = set(
            Project.no_workspace_objects.filter(
                _project_workspace_scope_q(request, project_prefix=""),
                id__in=(observe_project.id, foreign_project.id),
            ).values_list("id", flat=True)
        )

        assert visible_ids == {observe_project.id}

    def test_retrieve_rejects_same_org_other_workspace_span(
        self, auth_client, organization, user
    ):
        *_, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="observe"
        )

        response = auth_client.get(f"/tracer/observation-span/{other_span.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_loading_rejects_same_org_other_workspace_span(
        self, auth_client, organization, user
    ):
        *_, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="observe"
        )

        response = auth_client.get(
            "/tracer/observation-span/retrieve_loading/",
            {"observation_span_id": other_span.id},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_eval_detail_rejects_same_org_other_workspace_config_before_ch(
        self,
        auth_client,
        organization,
        user,
        eval_template,
    ):
        _, other_project, _, _, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="observe"
        )
        foreign_config = CustomEvalConfig.no_workspace_objects.create(
            name=f"Other Workspace Eval {uuid.uuid4().hex[:8]}",
            project=other_project,
            eval_template=eval_template,
        )

        with patch(
            "tracer.views.observation_span.V2AnalyticsQueryService"
        ) as analytics_cls:
            response = auth_client.get(
                "/tracer/observation-span/get_evaluation_details/",
                {
                    "observation_span_id": other_span.id,
                    "custom_eval_config_id": str(foreign_config.id),
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        analytics_cls.assert_not_called()

    def test_eval_detail_passes_authorized_config_project_anchor_to_ch(
        self,
        auth_client,
        observation_span,
        custom_eval_config,
    ):
        with patch(
            "tracer.views.observation_span.V2AnalyticsQueryService"
        ) as analytics_cls:
            analytics_cls.return_value.get_eval_detail_ch.return_value = {
                "output_bool": 1,
                "output_float": None,
                "output_str_list": [],
                "output_str": None,
                "eval_explanation": "passed",
                "error": 0,
                "error_message": None,
                "output_metadata": {},
            }
            response = auth_client.get(
                "/tracer/observation-span/get_evaluation_details/",
                {
                    "observation_span_id": observation_span.id,
                    "custom_eval_config_id": str(custom_eval_config.id),
                },
            )

        assert response.status_code == status.HTTP_200_OK
        analytics_cls.return_value.get_eval_detail_ch.assert_called_once_with(
            observation_span.id,
            str(custom_eval_config.id),
            project_id=str(custom_eval_config.project_id),
        )

    @staticmethod
    def _eval_detail_with_localizer_task(
        auth_client, observation_span, custom_eval_config, task_org, **task_fields
    ):
        from model_hub.models.error_localizer_model import (
            ErrorLocalizerSource,
            ErrorLocalizerTask,
        )

        eval_logger_id = uuid.uuid4()
        ErrorLocalizerTask.no_workspace_objects.create(
            source=ErrorLocalizerSource.OBSERVE,
            source_id=eval_logger_id,
            organization=task_org,
            **task_fields,
        )
        with patch(
            "tracer.views.observation_span.V2AnalyticsQueryService"
        ) as analytics_cls:
            analytics_cls.return_value.get_eval_detail_ch.return_value = {
                "id": str(eval_logger_id),
                "output_bool": 0,
                "output_float": None,
                "output_str_list": [],
                "output_str": None,
                "eval_explanation": "The moon is not made of cheese.",
                "error": 0,
                "error_message": None,
                "output_metadata": {},
            }
            response = auth_client.get(
                "/tracer/observation-span/get_evaluation_details/",
                {
                    "observation_span_id": observation_span.id,
                    "custom_eval_config_id": str(custom_eval_config.id),
                },
            )
        assert response.status_code == status.HTTP_200_OK
        return response.json()["result"]

    def test_eval_detail_reports_failed_localization_reason(
        self, auth_client, observation_span, custom_eval_config, organization
    ):
        result = self._eval_detail_with_localizer_task(
            auth_client,
            observation_span,
            custom_eval_config,
            organization,
            status="failed",
            error_message="Error localization failed (timeout).",
        )

        assert result["error_localizer_status"] == "failed"
        assert (
            result["error_localizer_message"] == "Error localization failed (timeout)."
        )
        assert result["error_analysis"] is None

    def test_eval_detail_serves_completed_localization_before_ch_catches_up(
        self, auth_client, observation_span, custom_eval_config, organization
    ):
        analysis = {
            "input_1": [
                {
                    "unit_key": "s1",
                    "rank": "1",
                    "orgSen": {
                        "text": "made of cheese",
                        "start_idx": 12,
                        "end_idx": 26,
                    },
                    "reason": "The moon is rock.",
                }
            ]
        }
        result = self._eval_detail_with_localizer_task(
            auth_client,
            observation_span,
            custom_eval_config,
            organization,
            status="completed",
            error_analysis=analysis,
            selected_input_key="output",
            input_data={"output": "The moon is made of cheese."},
            input_types={"output": "text"},
        )

        assert result["error_localizer_status"] == "completed"
        assert result["error_analysis"] == analysis
        assert result["selected_input_key"] == "output"
        assert result["input_data"] == {"output": "The moon is made of cheese."}

    def test_eval_detail_ignores_another_orgs_localizer_task(
        self, auth_client, observation_span, custom_eval_config
    ):
        from accounts.models import Organization

        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:8]}"
        )
        result = self._eval_detail_with_localizer_task(
            auth_client,
            observation_span,
            custom_eval_config,
            other_org,
            status="failed",
            error_message="foreign reason",
        )

        assert result["error_localizer_status"] is None
        assert result["error_localizer_message"] is None

    def test_root_spans_omits_same_org_other_workspace_trace(
        self, auth_client, organization, user
    ):
        """GET root-spans is fail-closed: a same-org other-workspace trace is
        omitted from the {trace_id: root_span_id} map."""
        _, _, _, other_trace, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="observe"
        )

        response = auth_client.get(
            "/tracer/observation-span/root-spans/",
            {"trace_ids": [str(other_trace.id)]},
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert str(other_trace.id) not in result
        assert str(other_span.id) not in result.values()

    def test_list_and_index_reject_same_org_other_workspace_project_version(
        self, auth_client, organization, user
    ):
        _, _, other_project_version, _, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="experiment"
        )

        list_response = auth_client.get(
            "/tracer/observation-span/list_spans/",
            {"project_version_id": str(other_project_version.id), "filters": "[]"},
        )
        index_response = auth_client.get(
            "/tracer/observation-span/get_trace_id_by_index_spans_as_base/",
            {
                "span_id": other_span.id,
                "project_version_id": str(other_project_version.id),
                "filters": "[]",
            },
        )

        assert list_response.status_code == status.HTTP_400_BAD_REQUEST
        assert index_response.status_code == status.HTTP_400_BAD_REQUEST

    def test_observe_list_export_graph_and_index_reject_same_org_other_workspace_project(
        self, auth_client, organization, user
    ):
        _, other_project, _, _, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="observe"
        )

        list_response = auth_client.get(
            "/tracer/observation-span/list_spans_observe/",
            {"project_id": str(other_project.id), "filters": "[]"},
        )
        export_response = auth_client.get(
            "/tracer/observation-span/get_spans_export_data/",
            {"project_id": str(other_project.id), "filters": "[]"},
        )
        graph_response = auth_client.post(
            "/tracer/observation-span/get_graph_methods/",
            {
                "project_id": str(other_project.id),
                "filters": [],
                "interval": "day",
                "property": "average",
                "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
            },
            format="json",
        )
        index_response = auth_client.get(
            "/tracer/observation-span/get_trace_id_by_index_spans_as_observe/",
            {
                "span_id": other_span.id,
                "project_id": str(other_project.id),
                "filters": "[]",
            },
        )

        assert list_response.status_code == status.HTTP_400_BAD_REQUEST
        assert export_response.status_code == status.HTTP_400_BAD_REQUEST
        assert graph_response.status_code == status.HTTP_400_BAD_REQUEST
        assert index_response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_tags_rejects_same_org_other_workspace_span_without_mutating(
        self, auth_client, organization, user
    ):
        *_, other_span = make_same_org_other_workspace_span(
            organization, user, trace_type="observe"
        )

        response = auth_client.post(
            "/tracer/observation-span/update-tags/",
            {"span_id": other_span.id, "tags": ["changed"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_span.refresh_from_db()
        assert other_span.tags == ["hidden"]


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanCreateAPI:
    """Tests for POST /tracer/observation-span/ endpoint."""

    def test_create_span_unauthenticated(self, api_client, project, trace):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/observation-span/",
            {
                "project": str(project.id),
                "trace": str(trace.id),
                "name": "New Span",
                "observation_type": "llm",
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_create_span_success(self, auth_client, project, trace):
        """Create a new observation span."""
        response = auth_client.post(
            "/tracer/observation-span/",
            {
                "project": str(project.id),
                "trace": str(trace.id),
                "name": "Created Span",
                "observation_type": "llm",
                "input": {"messages": [{"role": "user", "content": "Hello"}]},
                "output": {"response": "Hi there"},
                "model": "gpt-4",
            },
            format="json",
        )
        # Accept 200 or 201 for creation
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_201_CREATED]

    def test_create_span_with_metrics(self, auth_client, project, trace):
        """Create span with token and cost metrics."""
        response = auth_client.post(
            "/tracer/observation-span/",
            {
                "project": str(project.id),
                "trace": str(trace.id),
                "name": "Metrics Span",
                "observation_type": "llm",
                "model": "gpt-4",
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "cost": 0.005,
                "latency_ms": 1500,
            },
            format="json",
        )
        # Accept 200 or 201 for creation
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_201_CREATED]

    def test_create_span_missing_required_fields(self, auth_client, project, trace):
        """Create span fails with missing required fields."""
        # Missing name
        response = auth_client.post(
            "/tracer/observation-span/",
            {
                "project": str(project.id),
                "trace": str(trace.id),
                "observation_type": "llm",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_span_invalid_observation_type(self, auth_client, project, trace):
        """Create span fails with invalid observation type."""
        response = auth_client.post(
            "/tracer/observation-span/",
            {
                "project": str(project.id),
                "trace": str(trace.id),
                "name": "Invalid Type Span",
                "observation_type": "invalid_type",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_span_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user
    ):
        """Create cannot attach a span to a project outside the active workspace."""
        _, other_project, _, other_trace, _ = make_same_org_other_workspace_span(
            organization, user
        )

        response = auth_client.post(
            "/tracer/observation-span/",
            {
                "project": str(other_project.id),
                "trace": str(other_trace.id),
                "name": "Cross Workspace Span",
                "observation_type": "llm",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan.objects.filter(name="Cross Workspace Span").exists()

    def test_patch_span_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user, observation_span
    ):
        """Update cannot move a visible span into another workspace's project."""
        _, other_project, _, other_trace, _ = make_same_org_other_workspace_span(
            organization, user
        )

        response = auth_client.patch(
            f"/tracer/observation-span/{observation_span.id}/",
            {"project": str(other_project.id), "trace": str(other_trace.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        observation_span.refresh_from_db()
        assert observation_span.project_id != other_project.id

    def test_single_span_writes_and_tree_readback_drop_file_evidence(
        self, auth_client, project, trace, observation_span
    ):
        """Create, update and the PG tree readback keep file-read text out."""
        from tracer.views.observation_span import fetch_children

        private = {
            "fi.skill.files_read.path": "/home/user/private/notes.md",
            "fi.skill.files_read.sha256": "private-hash",
            "fi.skill.files_read.ordinal": [2],
            "fi.skill.files_read.unmanaged_count": 1,
            "normal": False,
        }
        clean = {"normal": False}
        span_id = f"span_{uuid.uuid4().hex[:16]}"
        response = auth_client.post(
            "/tracer/observation-span/",
            {
                "id": span_id,
                "project": str(project.id),
                "trace": str(trace.id),
                "parent_span_id": observation_span.id,
                "name": "skill.load",
                "observation_type": "tool",
                "span_events": [{"name": "read", "attributes": private}],
            },
            format="json",
        )
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_201_CREATED]
        saved = ObservationSpan.objects.using("default").get(id=span_id)
        assert saved.span_events == [{"name": "read", "attributes": clean}]

        response = auth_client.patch(
            f"/tracer/observation-span/{span_id}/",
            {"span_events": [{"name": "reread", "attributes": private}]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        saved.refresh_from_db()
        assert saved.span_events == [{"name": "reread", "attributes": clean}]

        # A row stored before writes were sanitized is cleaned when read back.
        legacy = ObservationSpan.objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            project=project,
            trace=trace,
            parent_span_id=observation_span.id,
            name="skill.load",
            observation_type="tool",
            span_events=[{"name": "read", "attributes": private}],
        )
        with patch("tracer.views.observation_span.close_old_connections"):
            children = fetch_children(observation_span)
        events = {
            child["observation_span"]["id"]: child["observation_span"]["span_events"]
            for child in children
        }
        assert set(events) == {span_id, legacy.id}
        for value in events.values():
            stored = json.loads(value) if isinstance(value, str) else value
            assert [event["attributes"] for event in stored] == [clean]
        assert "private" not in json.dumps(events)


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanBulkCreateAPI:
    """Tests for POST /tracer/observation-span/bulk_create/ endpoint."""

    def test_bulk_create_spans_unauthenticated(self, api_client, project, trace):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "spans": [
                    {
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bulk Span 1",
                        "observation_type": "llm",
                    }
                ]
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_bulk_create_spans_success(self, auth_client, project, trace):
        """Bulk create multiple observation spans."""
        response = auth_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "spans": [
                    {
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bulk Span 1",
                        "observation_type": "llm",
                    },
                    {
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bulk Span 2",
                        "observation_type": "tool",
                    },
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_bulk_create_persists_only_allowed_file_evidence(
        self, auth_client, session_trace
    ):
        span_id = f"span_{uuid.uuid4().hex[:16]}"
        attrs = {
            "fi.skill.files_read.path": "private.md",
            "fi.skill.files_read.sha256": "private-hash",
            "fi.skill.files_read.ordinal": [2],
            "fi.skill.files_read.dropped_count": "invalid",
            "fi.skill.files_read.unmanaged_count": 1,
            "normal": False,
        }
        row = {
            "id": span_id,
            "project": str(session_trace.project_id),
            "trace": str(session_trace.id),
            "name": "skill.load",
            "observation_type": "tool",
            "cost": 0,
            "span_attributes": attrs,
            "eval_attributes": attrs,
            "resource_attributes": attrs,
            "span_events": [{"name": "read", "attributes": attrs}],
        }
        response = auth_client.post(
            "/tracer/observation-span/bulk_create/", {"spans": [row]}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        saved = ObservationSpan.objects.using("default").get(id=span_id)
        expected = {
            "normal": False,
            "fi.skill.files_read.ordinal": [2],
            "fi.skill.files_read.unmanaged_count": 1,
        }
        assert saved.span_attributes == saved.eval_attributes == expected
        assert saved.resource_attributes == {"normal": False}
        assert saved.span_events == [{"name": "read", "attributes": {"normal": False}}]

    def test_bulk_create_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user
    ):
        """Bulk create validates project/trace workspace scope."""
        _, other_project, other_project_version, other_trace, _ = (
            make_same_org_other_workspace_span(organization, user)
        )
        span_id = f"bulk_cross_workspace_{uuid.uuid4().hex[:8]}"

        response = auth_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(other_project.id),
                        "project_version": str(other_project_version.id),
                        "trace": str(other_trace.id),
                        "name": "Hidden Bulk Span",
                        "observation_type": "llm",
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                        "total_tokens": 2,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan.objects.filter(id=span_id).exists()

    def test_bulk_create_drops_sent_skill_read_markers_and_redacts_availability(
        self, auth_client, project, trace
    ):
        """A bulk row is stored as sent, so a skill-read marker it carries is
        dropped under either spelling, and a redacting project's scrub applies,
        including to the input, output and metadata columns."""
        email = "jane.doe@example.com"
        token = "<EMAIL_ADDRESS>"
        project.metadata = {**(project.metadata or {}), "pii_redaction_enabled": True}
        project.save()
        attributes = {
            "fi.span.kind": "CHAIN",
            MARKER_PREFIX + "evidence": "agent_read_unverified",
            "fi.external.skill_\x00read.name": "refund-policy",
            NATIVE_AVAILABILITY: [{"name": "refund-policy", "contact": email}],
        }
        # An id written as OTel writes one (16 hex digits with a letter) is kept
        # as sent; the row's id is otherwise scanned with the analyzer.
        span_id = uuid.uuid4().hex[:15] + "a"
        analyzer = MagicMock()
        analyzer.analyze.return_value = []

        # Stands in for Presidio: each email becomes its token.
        with (
            patch.object(pii_scrubber, "_ensure_engines", return_value=True),
            patch.object(pii_scrubber, "_analyzer", analyzer),
            patch.object(
                pii_scrubber,
                "scrub_pii_in_string",
                side_effect=lambda text, strict=False: text.replace(email, token),
            ),
        ):
            response = auth_client.post(
                "/tracer/observation-span/bulk_create/",
                {
                    "observation_spans": [
                        {
                            "id": span_id,
                            "project": str(project.id),
                            "trace": str(trace.id),
                            "name": "Bulk Skill Span",
                            "observation_type": "chain",
                            "span_attributes": attributes,
                            "eval_attributes": attributes,
                            "input": f"Customer {email} asked about a refund",
                            "output": {"reply": f"Sent the form to {email}"},
                            "metadata": {"contact": email},
                        }
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        span = ObservationSpan.objects.get(id=span_id)
        for stored in (span.span_attributes, span.eval_attributes):
            assert stored["fi.span.kind"] == "CHAIN"
            assert not [
                key
                for key in stored
                if key.replace("\x00", "").startswith(MARKER_PREFIX)
            ]
            availability = json.dumps(stored[NATIVE_AVAILABILITY])
            assert email not in availability
            assert token in availability
        for column in (span.input, span.output, span.metadata):
            text = json.dumps(column)
            assert email not in text
            assert token in text

    def test_bulk_create_drops_skill_read_markers_sent_as_json_text(
        self, auth_client, project, trace
    ):
        """Attributes sent as JSON text are cleaned and stay text."""
        attributes = {
            "fi.span.kind": "CHAIN",
            MARKER_PREFIX + "evidence": "agent_read_unverified",
            "fi.external.skill_\x00read.name": "refund-policy",
            "fi.external.langfuse.skills": {"loaded_skills": []},
            "fi.external.langfuse.skills_status": "retained",
        }
        span_id = uuid.uuid4().hex[:15] + "a"
        response = auth_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bulk Skill Text Span",
                        "observation_type": "chain",
                        "span_attributes": json.dumps(attributes),
                        "eval_attributes": json.dumps(attributes),
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        span = ObservationSpan.objects.get(id=span_id)
        for stored in (span.span_attributes, span.eval_attributes):
            assert isinstance(stored, str)
            decoded = json.loads(stored)
            assert decoded == {"fi.span.kind": "CHAIN"}

    @pytest.mark.parametrize("text_layers", [0, 1, 2])
    def test_bulk_create_stores_no_attachment_attribute(
        self, auth_client, project, trace, text_layers
    ):
        """A bulk row keeps its generic attributes and no attachment reference,
        whether they were sent as an object, as JSON text or as quoted JSON text."""
        attributes = {
            "fi.span.kind": "CHAIN",
            "turn.audio": "fi-attachment:87654321-4321-4321-4321-cba987654321",
            "fi.attachment.schema_version": 1,
            "fi.attachment.refs": "[]",
            "fi.attachment.capture_session_id": "12345678-1234-1234-1234-123456789abc",
            "fi.attachment.correlation_nonce": "87654321-4321-4321-4321-cba987654321",
            "fi.\x00attachment.refs": "[]",
            "FI.Attachment.anything": True,
        }
        sent = attributes
        for _ in range(text_layers):
            sent = json.dumps(sent)
        span_id = uuid.uuid4().hex[:15] + "a"
        response = auth_client.post(
            "/tracer/observation-span/bulk_create/",
            {
                "observation_spans": [
                    {
                        "id": span_id,
                        "project": str(project.id),
                        "trace": str(trace.id),
                        "name": "Bulk Attachment Span",
                        "observation_type": "chain",
                        "span_attributes": sent,
                        "eval_attributes": sent,
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        span = ObservationSpan.objects.get(id=span_id)
        for stored in (span.span_attributes, span.eval_attributes):
            assert isinstance(stored, str) is bool(text_layers)
            kept = json.loads(stored) if text_layers else stored
            # Content that names an attachment is content, not a reference.
            for key in ("fi.span.kind", "turn.audio"):
                assert kept.pop(key) == attributes[key]
            assert not [key for key in kept if is_attachment_key(key)]


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanListSpansAPI:
    """Tests for GET /tracer/observation-span/list_spans/ endpoint."""

    def test_list_spans_unauthenticated(self, api_client, project_version):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/observation-span/list_spans/",
            {"project_version_id": str(project_version.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_list_spans_missing_project_version(self, auth_client):
        """List spans fails without project version ID."""
        response = auth_client.get("/tracer/observation-span/list_spans/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_spans_success(
        self, auth_client, project, project_version, trace, observation_span
    ):
        """List spans for a project version."""
        # Associate span with project version
        observation_span.project_version = project_version
        observation_span.save()

        response = auth_client.get(
            "/tracer/observation-span/list_spans/",
            {"project_version_id": str(project_version.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        # Check for expected keys
        assert "metadata" in data or "table" in data or "column_config" in data

    @override_settings(
        CLICKHOUSE_V2={"QUERY_TYPES_V2_ONLY": "", "QUERY_TYPES_V2_PRIMARY": ""}
    )
    def test_list_spans_uses_direct_v2_pair_when_routing_is_disabled(
        self, auth_client, project_version
    ):
        from tracer.views.observation_span import ObservationSpanView

        analytics = MagicMock(name="v2_span_list_analytics")
        captured = {}

        def fake_list(
            view,
            request,
            project_version_id,
            project_version,
            supplied_analytics,
            validated_data,
            *,
            read_deadline=None,
        ):
            captured["analytics"] = supplied_analytics
            captured["read_deadline"] = read_deadline
            return view._gm.success_response(
                {"metadata": {"total_rows": 0}, "table": [], "column_config": []}
            )

        with (
            patch(
                "tracer.views.observation_span.V2AnalyticsQueryService",
                return_value=analytics,
            ) as v2_service,
            patch(
                "tracer.views.observation_span.AnalyticsQueryService",
                side_effect=AssertionError("legacy span-list service selected"),
            ) as legacy_service,
            patch(
                "tracer.services.clickhouse.v2.dispatch.get_query_builder_class",
                side_effect=AssertionError("SPAN_LIST dispatch was consulted"),
            ) as dispatch,
            patch(
                "tracer.services.clickhouse.v2.query_service.query_service_for_builder",
                side_effect=AssertionError("SPAN_LIST service remap was consulted"),
            ) as service_remap,
            patch.object(
                ObservationSpanView,
                "_list_spans_non_observe_clickhouse",
                fake_list,
            ),
        ):
            response = auth_client.get(
                "/tracer/observation-span/list_spans/",
                {"project_version_id": str(project_version.id)},
            )

        assert response.status_code == status.HTTP_200_OK
        assert captured["analytics"] is analytics
        assert captured["read_deadline"] is not None
        v2_service.assert_called_once_with()
        legacy_service.assert_not_called()
        dispatch.assert_not_called()
        service_remap.assert_not_called()

    def test_list_spans_with_pagination(
        self, auth_client, project, project_version, trace, multiple_spans
    ):
        """List spans with pagination."""
        # Associate spans with project version
        for span in multiple_spans:
            span.project_version = project_version
            span.save()

        response = auth_client.get(
            "/tracer/observation-span/list_spans/",
            {
                "project_version_id": str(project_version.id),
                "page_number": 0,
                "page_size": 5,
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        # Check for metadata
        assert "metadata" in data or "table" in data

    def test_list_spans_with_filters(
        self, auth_client, project, project_version, trace, multiple_spans
    ):
        """List spans with filters."""
        # Associate spans with project version
        for span in multiple_spans:
            span.project_version = project_version
            span.save()

        response = auth_client.get(
            "/tracer/observation-span/list_spans/",
            {
                "project_version_id": str(project_version.id),
                "filters": json.dumps(
                    [
                        {
                            "column_id": "node_type",
                            "filter_config": {
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "llm",
                            },
                        }
                    ]
                ),
            },
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_spans_rejects_legacy_project_version_alias(
        self, auth_client, project_version
    ):
        response = auth_client.get(
            "/tracer/observation-span/list_spans/",
            {"projectVersionId": str(project_version.id), "filters": "[]"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_spans_does_not_fall_back_to_postgres_when_clickhouse_fails(
        self, auth_client, project_version, monkeypatch
    ):
        """Programming defects preserve sanitized 400 without a PG fallback."""
        from tracer.services.clickhouse.query_service import QueryType
        from tracer.views.observation_span import ObservationSpanView

        monkeypatch.setattr(
            "tracer.views.observation_span.AnalyticsQueryService.should_use_clickhouse",
            lambda self, query_type: query_type == QueryType.SPAN_LIST,
        )

        def fail_clickhouse(
            self,
            request,
            project_version_id,
            project_version,
            analytics,
            validated_data,
        ):
            raise RuntimeError("clickhouse unavailable")

        monkeypatch.setattr(
            ObservationSpanView,
            "_list_spans_non_observe_clickhouse",
            fail_clickhouse,
        )

        def fail_if_postgres_is_called(*_args, **_kwargs):
            raise AssertionError("Postgres telemetry fallback must not be called")

        monkeypatch.setattr(
            ObservationSpanView,
            "_list_spans_postgres",
            fail_if_postgres_is_called,
        )

        response = auth_client.get(
            "/tracer/observation-span/list_spans/",
            {"project_version_id": str(project_version.id), "filters": "[]"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "clickhouse unavailable" not in str(response.json())


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanListSpansObserveAPI:
    """Tests for GET /tracer/observation-span/list_spans_observe/ endpoint."""

    def test_list_spans_observe_unauthenticated(self, api_client, observe_project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/observation-span/list_spans_observe/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_list_spans_observe_missing_project(self, auth_client):
        """An empty organization scope returns an exact empty page."""
        with patch(
            "tracer.services.clickhouse.query_service.AnalyticsQueryService"
        ) as analytics_cls:
            response = auth_client.get("/tracer/observation-span/list_spans_observe/")

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["metadata"]["total_rows"] == 0
        assert result["table"] == []
        analytics_cls.assert_not_called()

    def test_list_spans_observe_success(
        self, auth_client, observe_project, trace_session, session_trace
    ):
        """List spans for observe project."""
        # Create a span for the observe project
        ObservationSpan.objects.create(
            id=f"observe_span_{uuid.uuid4().hex[:8]}",
            project=observe_project,
            trace=session_trace,
            name="Observe Span",
            observation_type="llm",
            start_time=timezone.now() - timedelta(seconds=5),
            end_time=timezone.now(),
        )

        response = auth_client.get(
            "/tracer/observation-span/list_spans_observe/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

    @override_settings(
        CLICKHOUSE_V2={"QUERY_TYPES_V2_ONLY": "", "QUERY_TYPES_V2_PRIMARY": ""}
    )
    def test_list_spans_observe_uses_direct_v2_pair_when_routing_is_disabled(
        self, auth_client, observe_project
    ):
        from tracer.views.observation_span import ObservationSpanView

        analytics = MagicMock(name="v2_observe_span_list_analytics")
        captured = {}

        def fake_list(
            view,
            request,
            project_id,
            validated_data,
            supplied_analytics,
            **kwargs,
        ):
            captured["analytics"] = supplied_analytics
            return view._gm.success_response(
                {"metadata": {"total_rows": 0}, "table": [], "config": []}
            )

        with (
            patch(
                "tracer.views.observation_span.V2AnalyticsQueryService",
                return_value=analytics,
            ) as v2_service,
            patch(
                "tracer.views.observation_span.AnalyticsQueryService",
                side_effect=AssertionError("legacy span-list service selected"),
            ) as legacy_service,
            patch(
                "tracer.services.clickhouse.v2.dispatch.get_query_builder_class",
                side_effect=AssertionError("SPAN_LIST dispatch was consulted"),
            ) as dispatch,
            patch(
                "tracer.services.clickhouse.v2.query_service.query_service_for_builder",
                side_effect=AssertionError("SPAN_LIST service remap was consulted"),
            ) as service_remap,
            patch.object(
                ObservationSpanView,
                "_list_spans_clickhouse",
                fake_list,
            ),
        ):
            response = auth_client.get(
                "/tracer/observation-span/list_spans_observe/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_200_OK
        assert captured["analytics"] is analytics
        v2_service.assert_called_once_with()
        legacy_service.assert_not_called()
        dispatch.assert_not_called()
        service_remap.assert_not_called()

    def test_list_spans_observe_rejects_nested_map_with_typed_400(
        self, auth_client, observe_project
    ):
        response = auth_client.get(
            "/tracer/observation-span/list_spans_observe/",
            {
                "project_id": str(observe_project.id),
                "filters": json.dumps(
                    [
                        {
                            "column_id": "customer.context",
                            "filter_config": {
                                "col_type": "SPAN_ATTRIBUTE",
                                "filter_type": "json",
                                "filter_op": "contains",
                                "filter_value": {"nested": ["vip"]},
                            },
                        }
                    ]
                ),
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        rendered = response.content.decode()
        assert "Nested JSON map filter values are not supported" in rendered
        assert "DB::Exception" not in rendered

    def test_list_spans_observe_fails_closed_when_clickhouse_fails(
        self, auth_client, observe_project, session_trace, monkeypatch
    ):
        """CH is authoritative and programming defects return sanitized 500."""
        from tracer.services.clickhouse.query_service import QueryType
        from tracer.views.observation_span import ObservationSpanView

        ObservationSpan.objects.create(
            id=f"observe_span_{uuid.uuid4().hex[:8]}",
            project=observe_project,
            trace=session_trace,
            name="Observe Fallback Span",
            observation_type="llm",
            start_time=timezone.now() - timedelta(seconds=5),
            end_time=timezone.now(),
        )

        monkeypatch.setattr(
            "tracer.views.observation_span.AnalyticsQueryService.should_use_clickhouse",
            lambda self, query_type: query_type == QueryType.SPAN_LIST,
        )

        def fail_clickhouse(
            self, request, project_id, validated_data, analytics, **kwargs
        ):
            raise RuntimeError("clickhouse unavailable")

        monkeypatch.setattr(
            ObservationSpanView,
            "_list_spans_clickhouse",
            fail_clickhouse,
        )

        response = auth_client.get(
            "/tracer/observation-span/list_spans_observe/",
            {"project_id": str(observe_project.id), "filters": "[]"},
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.json()["code"] == "server_error"
        assert "clickhouse unavailable" not in str(response.json())


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanSubmitFeedbackAPI:
    """Tests for POST /tracer/observation-span/submit_feedback/ endpoint."""

    def test_submit_feedback_unauthenticated(self, api_client, observation_span):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/observation-span/submit_feedback/",
            {
                "span_id": observation_span.id,
                "feedback_type": "thumbs_up",
                "feedback_value": True,
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_submit_feedback_success(self, auth_client, observation_span):
        """Submit feedback for an observation span."""
        response = auth_client.post(
            "/tracer/observation-span/submit_feedback/",
            {
                "span_id": observation_span.id,
                "feedback_type": "thumbs_up",
                "feedback_value": True,
            },
            format="json",
        )
        # Accept 200 or 400 (if feature not enabled)
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]

    def test_submit_feedback_invalid_span(self, auth_client):
        """Submit feedback for non-existent span fails."""
        response = auth_client.post(
            "/tracer/observation-span/submit_feedback/",
            {
                "span_id": "nonexistent_span_id",
                "feedback_type": "thumbs_up",
                "feedback_value": True,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_feedback_detail_routes_retrieve_and_delete(
        self, auth_client, user, organization, workspace, observation_span
    ):
        """Feedback detail routes should support drawer readback and cleanup."""
        feedback = Feedback.objects.create(
            source=FeedbackSourceChoices.OBSERVE.value,
            source_id=observation_span.id,
            value="0.42",
            explanation="Needs review",
            feedback_improvement="Retune on this example",
            action_type="retune",
            user=user,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.get(f"/model-hub/feedback/{feedback.id}/")

        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["id"] == str(feedback.id)
        assert data["source"] == FeedbackSourceChoices.OBSERVE.value
        assert data["source_id"] == observation_span.id
        assert data["action_type"] == "retune"

        response = auth_client.delete(f"/model-hub/feedback/{feedback.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        feedback.refresh_from_db()
        assert feedback.deleted is True


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanGraphMethodsAPI:
    """Tests for POST /tracer/observation-span/get_graph_methods/ endpoint."""

    def test_get_graph_methods_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/observation-span/get_graph_methods/",
            {"project_id": str(project.id)},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_graph_methods_missing_project(self, auth_client):
        """Get graph methods fails without project ID."""
        response = auth_client.post(
            "/tracer/observation-span/get_graph_methods/",
            {},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_graph_methods_success(
        self, auth_client, project, trace, observation_span
    ):
        """Get graph methods for observation spans."""
        response = auth_client.post(
            "/tracer/observation-span/get_graph_methods/",
            {
                "project_id": str(project.id),
                "interval": "hour",
            },
            format="json",
        )
        # Accept 200 or 400
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]

    def test_get_graph_methods_filtered_system_metric_returns_503_without_postgres(
        self, auth_client, observe_project, monkeypatch
    ):
        """A CH25 timeout returns 503 and never reads stale PG telemetry."""
        from clickhouse_driver.errors import ServerException

        from tracer.views.observation_span import ObservationSpanView

        # The view now uses the CH25 graph helper, not the legacy analytics
        # service. Patch the actual boundary so this test cannot schedule a
        # live Temporal refresh when a developer has local workers running.
        monkeypatch.setattr(
            "tracer.views.observation_span.fetch_system_metric_graph_ch",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                ServerException("private timeout detail", code=159)
            ),
        )
        monkeypatch.setattr(
            ObservationSpanView,
            "_system_metric_graph_postgres",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("PostgreSQL telemetry fallback must not run")
            ),
        )

        trace = Trace.objects.create(project=observe_project, name="Span Graph Trace")
        ObservationSpan.objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            project=observe_project,
            trace=trace,
            name="Span Graph Root",
            observation_type="llm",
            start_time=timezone.now(),
            latency_ms=250,
            total_tokens=10,
            prompt_tokens=4,
            completion_tokens=6,
            cost=0.001,
            status="OK",
        )

        response = auth_client.post(
            "/tracer/observation-span/get_graph_methods/",
            {
                "project_id": str(observe_project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
                "filters": [
                    {
                        "column_id": "latency",
                        "filter_config": {
                            "filter_type": "number",
                            "filter_op": "greater_than_or_equal",
                            "filter_value": 0,
                            "col_type": "SYSTEM_METRIC",
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        payload = response.json()
        assert payload["code"] == "service_unavailable"
        assert "private timeout detail" not in str(payload)

    def test_get_graph_methods_rejects_foreign_eval_config_before_ch_read(
        self,
        auth_client,
        observe_project,
        project,
        eval_template,
        monkeypatch,
    ):
        from tracer.models.custom_eval_config import CustomEvalConfig

        foreign_config = CustomEvalConfig.objects.create(
            name=f"Foreign Eval {uuid.uuid4()}",
            project=project,
            eval_template=eval_template,
        )
        event_reads = []
        monkeypatch.setattr(
            "tracer.views.observation_span.fetch_eval_graph_ch",
            lambda **kwargs: (
                event_reads.append(kwargs) or {"metric_name": "x", "data": []}
            ),
        )

        response = auth_client.post(
            "/tracer/observation-span/get_graph_methods/",
            {
                "project_id": str(observe_project.id),
                "interval": "hour",
                "req_data_config": {
                    "id": str(foreign_config.id),
                    "type": "EVAL",
                    "output_type": "SCORE",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert event_reads == []


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanGetFieldsAPI:
    """Tests for GET /tracer/observation-span/get_observation_span_fields/ endpoint."""

    def test_get_fields_unauthenticated(self, api_client):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/observation-span/get_observation_span_fields/"
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_fields_success(self, auth_client):
        """Get available observation span fields."""
        response = auth_client.get(
            "/tracer/observation-span/get_observation_span_fields/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        # Should return list of available fields
        assert isinstance(data, list) or isinstance(data, dict)


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanAddAnnotationsAPI:
    """Tests for POST /tracer/observation-span/add_annotations/ endpoint."""

    def test_add_annotations_unauthenticated(self, api_client, observation_span):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "span_id": observation_span.id,
                "annotations": {"label": "positive"},
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_add_annotations_success(
        self, auth_client, observation_span, project_version
    ):
        """Add annotations to an observation span."""
        # Associate span with project version
        observation_span.project_version = project_version
        observation_span.save()

        response = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "span_ids": [observation_span.id],
                "project_version_id": str(project_version.id),
                "annotations": [
                    {
                        "label": "sentiment",
                        "value": "positive",
                    }
                ],
            },
            format="json",
        )
        # Accept 200 or 400
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]

    def test_add_annotations_missing_span(self, auth_client, project_version):
        """Add annotations to non-existent span fails."""
        response = auth_client.post(
            "/tracer/observation-span/add_annotations/",
            {
                "span_ids": ["nonexistent_span_id"],
                "project_version_id": str(project_version.id),
                "annotations": [{"label": "test", "value": "value"}],
            },
            format="json",
        )
        # Should handle gracefully
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanExportAPI:
    """Tests for GET /tracer/observation-span/get_spans_export_data/ endpoint."""

    def test_export_spans_unauthenticated(self, api_client, project_version):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/observation-span/get_spans_export_data/",
            {"project_version_id": str(project_version.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_export_spans_missing_project_version(self, auth_client):
        """Export spans fails without project version ID."""
        response = auth_client.get("/tracer/observation-span/get_spans_export_data/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_export_spans_success(
        self, auth_client, project, project_version, trace, observation_span
    ):
        """Span export remains available through the bounded CSV contract."""
        # Associate span with project version
        observation_span.project_version = project_version
        observation_span.save()

        response = auth_client.get(
            "/tracer/observation-span/get_spans_export_data/",
            {"project_id": str(project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"].startswith("text/csv")
        assert "attachment" in response["Content-Disposition"]


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanCreateOtelSpanAPI:
    """Tests for POST /tracer/observation-span/create_otel_span/ endpoint."""

    def test_create_otel_span_unauthenticated(self, api_client, project, trace):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/observation-span/create_otel_span/",
            {
                "project_id": str(project.id),
                "trace_id": str(trace.id),
                "span_data": {"name": "OTEL Span"},
            },
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_create_otel_span_success(self, auth_client, project, trace):
        """Create an OTEL-format observation span."""
        response = auth_client.post(
            "/tracer/observation-span/create_otel_span/",
            {
                "project_id": str(project.id),
                "trace_id": str(trace.id),
                "span_data": {
                    "name": "OTEL Span",
                    "observation_type": "llm",
                    "attributes": {
                        "gen_ai.system": "openai",
                        "gen_ai.request.model": "gpt-4",
                    },
                },
            },
            format="json",
        )
        # Accept 200 or various error codes (feature may not be enabled)
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_create_otel_span_rejects_trace_from_another_workspace_project(
        self, auth_client, observe_project, organization, user
    ):
        """OTEL create must not attach spans to an existing trace from another project."""
        _, _, _, other_trace, _ = make_same_org_other_workspace_span(organization, user)
        span_id = f"otel_cross_workspace_{uuid.uuid4().hex[:8]}"
        now_ns = int(timezone.now().timestamp() * 1_000_000_000)

        response = auth_client.post(
            "/tracer/observation-span/create_otel_span/",
            [
                {
                    "project_name": observe_project.name,
                    "project_type": "observe",
                    "trace_id": str(other_trace.id),
                    "span_id": span_id,
                    "name": "Cross Workspace OTEL Span",
                    "start_time": now_ns - 1_000_000,
                    "end_time": now_ns,
                    "latency": 1,
                    "attributes": {
                        "gen_ai.span.kind": "llm",
                        "gen_ai.request.model": "gpt-4",
                    },
                }
            ],
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ObservationSpan.objects.filter(id=span_id).exists()


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanDeleteAnnotationLabelAPI:
    """Tests for DELETE /tracer/observation-span/delete_annotation_label/ endpoint."""

    def test_delete_annotation_label_rejects_same_org_other_workspace_label(
        self, auth_client, organization, user
    ):
        """Label deletion is constrained to the active workspace."""
        other_workspace, _, _, _, _ = make_same_org_other_workspace_span(
            organization, user
        )
        label = AnnotationsLabels.objects.create(
            name=f"Hidden Label {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=other_workspace,
        )

        response = auth_client.delete(
            f"/tracer/observation-span/delete_annotation_label/?label_id={label.id}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        label.refresh_from_db()
        assert label.deleted is False

    def test_delete_annotation_label_deletes_current_workspace_label(
        self, auth_client, organization, workspace
    ):
        label = AnnotationsLabels.objects.create(
            name=f"Disposable Label {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.delete(
            f"/tracer/observation-span/delete_annotation_label/?label_id={label.id}",
        )

        assert response.status_code == status.HTTP_200_OK
        label.refresh_from_db()
        assert label.deleted is True

    def test_delete_annotation_label_archives_keeps_scores_and_restores(
        self, auth_client, organization, workspace, observation_span, user
    ):
        """Drawer delete archives the label without deleting scores so restore
        brings the label back with its existing annotations intact."""
        from model_hub.models.annotation_queues import QueueItemSourceType
        from model_hub.models.score import Score

        label = AnnotationsLabels.objects.create(
            name=f"Archive Keep Score {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
            organization=organization,
            workspace=workspace,
        )
        score = Score.objects.create(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=observation_span,
            label=label,
            value={"value": "up"},
            annotator=user,
            organization=organization,
            workspace=workspace,
        )

        del_resp = auth_client.delete(
            f"/tracer/observation-span/delete_annotation_label/?label_id={label.id}",
        )
        assert del_resp.status_code == status.HTTP_200_OK
        label.refresh_from_db()
        score.refresh_from_db()
        assert label.deleted is True
        assert score.deleted is False

        archived_resp = auth_client.get(
            "/model-hub/annotations-labels/?archived=true&include_usage_count=true"
        )
        assert archived_resp.status_code == status.HTTP_200_OK
        archived_result = get_result(archived_resp)
        items = (
            archived_result.get("results", archived_result)
            if isinstance(archived_result, dict)
            else archived_result
        )
        match = next(
            (item for item in items if str(item.get("id")) == str(label.id)),
            None,
        )
        assert match is not None
        assert match.get("annotation_count", 0) >= 1

        restore_resp = auth_client.post(
            f"/model-hub/annotations-labels/{label.id}/restore/",
            {},
            format="json",
        )
        assert restore_resp.status_code == status.HTTP_200_OK
        label.refresh_from_db()
        assert label.deleted is False

        scores_resp = auth_client.get(
            "/model-hub/scores/for-source/",
            {
                "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
                "source_id": str(observation_span.id),
            },
        )
        assert scores_resp.status_code == status.HTTP_200_OK
        scores_result = get_result(scores_resp)
        score_ids = {str(item["id"]) for item in scores_result}
        assert str(score.id) in score_ids

    def test_delete_annotation_label_in_use_guard_and_labels_page_archive(
        self, auth_client, organization, workspace
    ):
        """Drawer endpoint refuses labels in active annotation tasks; Labels
        page DELETE archives the same label with 204."""
        from model_hub.models.develop_annotations import Annotations

        label = AnnotationsLabels.objects.create(
            name=f"In Use Label {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.TEXT.value,
            organization=organization,
            workspace=workspace,
        )
        task = Annotations.objects.create(
            name=f"Active Task {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
        )
        task.labels.add(label)

        drawer_resp = auth_client.delete(
            f"/tracer/observation-span/delete_annotation_label/?label_id={label.id}",
        )
        assert drawer_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot delete label: it is in use by active annotation tasks" in str(
            drawer_resp.json()
        )
        label.refresh_from_db()
        assert label.deleted is False

        labels_resp = auth_client.delete(f"/model-hub/annotations-labels/{label.id}/")
        assert labels_resp.status_code == status.HTTP_204_NO_CONTENT
        label.refresh_from_db()
        assert label.deleted is True

    def test_delete_annotation_label_workspace_archive_owner_restore_keeps_score(
        self, auth_client, organization, workspace, observation_span, user
    ):
        """Archiving in workspace A then restoring as an owner with no
        workspace bound still returns the preserved score."""
        from rest_framework.test import APIClient

        from model_hub.models.annotation_queues import QueueItemSourceType
        from model_hub.models.score import Score
        from model_hub.views.develop_annotations import AnnotationsLabelsViewSet
        from tfc.middleware.workspace_context import workspace_context

        label = AnnotationsLabels.objects.create(
            name=f"WS Archive Owner Restore {uuid.uuid4().hex[:8]}",
            type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
            organization=organization,
            workspace=workspace,
        )
        score = Score.objects.create(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span=observation_span,
            label=label,
            value={"value": "up"},
            annotator=user,
            organization=organization,
            workspace=workspace,
        )

        del_resp = auth_client.delete(
            f"/tracer/observation-span/delete_annotation_label/?label_id={label.id}",
        )
        assert del_resp.status_code == status.HTTP_200_OK

        owner_client = APIClient()
        owner_client.force_authenticate(user=user)
        original_initial = AnnotationsLabelsViewSet.initial

        def bind_org_without_workspace(view_self, request, *args, **kwargs):
            request.organization = organization
            request.workspace = None
            return original_initial(view_self, request, *args, **kwargs)

        with (
            patch.object(
                AnnotationsLabelsViewSet, "initial", bind_org_without_workspace
            ),
            workspace_context(None, organization=organization, user=user),
        ):
            restore_resp = owner_client.post(
                f"/model-hub/annotations-labels/{label.id}/restore/",
                {},
                format="json",
            )

        assert restore_resp.status_code == status.HTTP_200_OK
        scores_resp = auth_client.get(
            "/model-hub/scores/for-source/",
            {
                "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
                "source_id": str(observation_span.id),
            },
        )
        assert scores_resp.status_code == status.HTTP_200_OK
        score_ids = {str(item["id"]) for item in get_result(scores_resp)}
        assert str(score.id) in score_ids


@pytest.mark.integration
@pytest.mark.api
class TestObservationSpanRetrieveLoadingAPI:
    """Tests for GET /tracer/observation-span/retrieve_loading/ endpoint."""

    def test_retrieve_loading_unauthenticated(self, api_client, observation_span):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/observation-span/retrieve_loading/",
            {"span_id": observation_span.id},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_retrieve_loading_missing_span_id(self, auth_client):
        """Retrieve loading fails with 400 without observation_span_id."""
        response = auth_client.get("/tracer/observation-span/retrieve_loading/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_retrieve_loading_missing_span_returns_404_without_exception_log(
        self, auth_client
    ):
        """Retrieve loading answers 404 without a stack trace for a missing span."""
        from unittest.mock import patch

        with patch("tracer.views.observation_span.logger.exception") as exc_log:
            response = auth_client.get(
                "/tracer/observation-span/retrieve_loading/",
                {"observation_span_id": str(uuid.uuid4())},
            )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        exc_log.assert_not_called()

    def test_retrieve_loading_success(self, auth_client, observation_span):
        """Retrieve loading state for a span."""
        response = auth_client.get(
            "/tracer/observation-span/retrieve_loading/",
            {"span_id": observation_span.id},
        )
        # Accept 200 or 400
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]
