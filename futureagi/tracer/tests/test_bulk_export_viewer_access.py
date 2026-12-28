"""Tests for workspace Viewer access to one-off trace/span bulk exports."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from model_hub.models.ai_model import AIModel
from tracer.models.bulk_export import BulkExportJob
from tracer.models.project import Project

pytestmark = pytest.mark.django_db


def _make_observe_project(organization, workspace, name: str) -> Project:
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def test_workspace_viewer_can_create_and_poll_one_off_export(
    organization, workspace, django_capture_on_commit_callbacks
):
    project = _make_observe_project(
        organization, workspace, f"viewer-export-{uuid.uuid4().hex[:6]}"
    )
    viewer_client = _viewer_client(organization, workspace)

    with (
        patch("tracer.views.bulk_export.process_bulk_export.delay") as mock_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        resp = viewer_client.post(
            "/tracer/bulk-exports/",
            {
                "project_id": str(project.id),
                "row_type": "traces",
                "filters": {"filters": [], "attribute_keys": []},
                "format": "csv",
            },
            format="json",
        )

    assert resp.status_code == 202, resp.content
    body = resp.json()
    assert body["status"] == "queued"
    job = BulkExportJob.objects.get(id=body["id"])
    assert job.project_id == project.id
    assert job.created_by is not None
    assert job.destination == {}
    mock_delay.assert_called_once_with(str(job.id))

    poll = viewer_client.get(f"/tracer/bulk-exports/{job.id}/")
    assert poll.status_code == 200
    assert poll.json()["id"] == str(job.id)


def test_other_workspace_viewer_gets_404_for_one_off_export(
    organization, workspace, django_capture_on_commit_callbacks
):
    project = _make_observe_project(
        organization, workspace, f"viewer-scope-{uuid.uuid4().hex[:6]}"
    )
    other_ws = Workspace.objects.create(
        name=f"Other-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
    )
    other_viewer_client = _viewer_client(organization, other_ws)

    with (
        patch("tracer.views.bulk_export.process_bulk_export.delay") as mock_delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        resp = other_viewer_client.post(
            "/tracer/bulk-exports/",
            {
                "project_id": str(project.id),
                "row_type": "traces",
                "filters": {"filters": [], "attribute_keys": []},
                "format": "csv",
            },
            format="json",
        )

    assert resp.status_code == 404
    assert not BulkExportJob.objects.filter(project=project).exists()
    mock_delay.assert_not_called()


def test_workspace_viewer_still_denied_export_schedule_creation(
    organization, workspace
):
    project = _make_observe_project(
        organization, workspace, f"viewer-sched-{uuid.uuid4().hex[:6]}"
    )
    viewer_client = _viewer_client(organization, workspace)

    resp = viewer_client.post(
        "/tracer/export-schedules/",
        {
            "project_id": str(project.id),
            "name": "Viewer Schedule",
        },
        format="json",
    )

    assert resp.status_code == 403
