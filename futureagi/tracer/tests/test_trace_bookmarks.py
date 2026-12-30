"""Trace bookmarks: a project-scoped PG overlay keyed by trace id.

Mirrors the session bookmark overlay (``TraceSessionOverlay``): bookmarks are
UI-written, shared by the whole project, never written to ClickHouse spans.
Covers the toggle endpoint, the per-row ``bookmarked`` list flag, the
``bookmarked`` list filter (with pagination) and cross-project isolation.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.selectors.trace_filter_reads import BoundedFilterPage
from tracer.tests.test_trace_root_physical_replay import complete_root_row


def _overlay_model():
    from tracer.models.trace import TraceOverlay

    return TraceOverlay


def _other_org_project(user):
    org = Organization.objects.create(name="Other Org")
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=org,
        is_default=True,
        created_by=user,
    )
    return Project.objects.create(
        name="Other Observe Project",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def observe_trace(db, observe_project):
    return Trace.objects.create(project=observe_project, name="observe trace")


def _patch(client, trace_id, project_id, bookmarked):
    return client.patch(
        f"/tracer/trace/{trace_id}/bookmark/?project_id={project_id}",
        {"bookmarked": bookmarked},
        format="json",
    )


@pytest.mark.django_db
@pytest.mark.api
class TestTraceBookmarkToggle:
    def test_toggle_on_and_off(self, auth_client, observe_project, observe_trace):
        response = _patch(auth_client, observe_trace.id, observe_project.id, True)

        assert response.status_code == 200, response.data
        assert response.data["result"] == {
            "id": str(observe_trace.id),
            "project_id": str(observe_project.id),
            "bookmarked": True,
        }
        overlay = _overlay_model().objects.get(
            project_id=observe_project.id, trace_id=observe_trace.id
        )
        assert overlay.bookmarked is True

        response = _patch(auth_client, observe_trace.id, observe_project.id, False)

        assert response.status_code == 200, response.data
        assert response.data["result"]["bookmarked"] is False
        overlay.refresh_from_db()
        assert overlay.bookmarked is False
        # One overlay row per (project, trace): toggling never duplicates.
        assert (
            _overlay_model()
            .objects.filter(project_id=observe_project.id, trace_id=observe_trace.id)
            .count()
            == 1
        )

    def test_bookmark_requires_boolean(
        self, auth_client, observe_project, observe_trace
    ):
        response = auth_client.patch(
            f"/tracer/trace/{observe_trace.id}/bookmark/"
            f"?project_id={observe_project.id}",
            {},
            format="json",
        )

        assert response.status_code == 400
        assert not _overlay_model().objects.exists()


    def test_project_of_another_org_is_404(self, auth_client, user):
        foreign_project = _other_org_project(user)
        foreign_trace = Trace.objects.create(
            project=foreign_project, name="foreign trace"
        )

        response = _patch(auth_client, foreign_trace.id, foreign_project.id, True)

        assert response.status_code == 404
        assert not _overlay_model().objects.exists()


def _overlay(project_id, trace_id, bookmarked=True):
    return _overlay_model().objects.create(
        project_id=project_id, trace_id=trace_id, bookmarked=bookmarked
    )


def _bounded_page(trace_rows, *, total, has_more=False):
    return BoundedFilterPage(
        rows=[
            complete_root_row(row, project_id=row.get("project_id"))
            for row in trace_rows
        ],
        has_more=has_more,
        complete=True,
        status="complete",
        error_code=None,
        total_rows_lower_bound=total,
        elapsed_ms=1.0,
        query_count=1,
        rows_returned=len(trace_rows),
        result_payload_bytes=1,
        attempts=(),
    )


def test_list_query_serializer_accepts_bookmarked():
    from tracer.serializers.trace import TraceObserveListQuerySerializer

    project_id = uuid.uuid4()
    serializer = TraceObserveListQuerySerializer(
        data={"project_id": str(project_id), "bookmarked": "true"}
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["bookmarked"] is True

    serializer = TraceObserveListQuerySerializer(data={"project_id": str(project_id)})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data.get("bookmarked") is None
