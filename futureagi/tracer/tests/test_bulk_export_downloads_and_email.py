"""Tests for background export completion emails and project Downloads job listing."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.models.project import Project
from tracer.services.bulk_export import ExportPage, run_export

pytestmark = pytest.mark.django_db


def _make_project(organization, workspace, name="Observe Downloads Project"):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _fake_destination():
    dest = MagicMock()
    dest.write.return_value = None
    dest.url.return_value = "https://downloads.example.test/signed.csv"
    return dest


def test_run_export_sends_completion_email_for_one_off_job(
    user, organization, workspace, settings
):
    settings.APP_BASE_URL = "https://app.example.test"
    project = _make_project(organization, workspace, name="Prod Observe")
    job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        filters={
            "filters": [
                {
                    "column_id": "input",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "contains",
                        "filter_value": "secret-filter-needle",
                    },
                }
            ]
        },
        format="csv",
    )

    def _read_page(_job, _cursor):
        return ExportPage(
            rows=[{"trace_id": "t-1"}, {"trace_id": "t-2"}],
            fields=["trace_id"],
            has_more=False,
            complete=True,
        )

    sent_messages = []

    def _capture_send(self, fail_silently=False):
        sent_messages.append(self)
        return 1

    with patch(
        "tracer.services.bulk_export.EmailMultiAlternatives.send",
        autospec=True,
        side_effect=_capture_send,
    ):
        run_export(str(job.id), destination=_fake_destination(), read_page=_read_page)

    job.refresh_from_db()
    assert job.status == "completed"
    assert job.row_count == 2
    assert len(sent_messages) == 1
    msg = sent_messages[0]
    assert msg.to == [user.email]
    assert project.name in msg.subject
    expected_url = f"https://app.example.test/dashboard/observe/{project.id}/downloads"
    assert expected_url in msg.body
    assert "2" in msg.body
    assert "secret-filter-needle" not in msg.body
    assert "secret-filter-needle" not in msg.subject


def test_run_export_email_failure_does_not_fail_completed_job(
    user, organization, workspace
):
    project = _make_project(organization, workspace)
    job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        row_type="spans",
        filters={},
        format="parquet",
    )

    def _read_page(_job, _cursor):
        return ExportPage(
            rows=[{"span_id": "s-1"}],
            fields=["span_id"],
            has_more=False,
            complete=True,
        )

    with patch(
        "tracer.services.bulk_export.EmailMultiAlternatives.send",
        side_effect=RuntimeError("smtp down"),
    ):
        run_export(str(job.id), destination=_fake_destination(), read_page=_read_page)

    job.refresh_from_db()
    assert job.status == "completed"
    assert job.row_count == 1
    assert job.error == ""


def test_run_export_does_not_send_one_off_email_for_scheduled_job(
    user, organization, workspace
):
    project = _make_project(organization, workspace)
    schedule = ExportSchedule.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        interval="daily",
        encrypted_credentials=b"enc",
    )
    job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        schedule=schedule,
        row_type="traces",
        filters={},
        format="csv",
    )

    def _read_page(_job, _cursor):
        return ExportPage(
            rows=[{"trace_id": "t-1"}],
            fields=["trace_id"],
            has_more=False,
            complete=True,
        )

    with patch("tracer.services.bulk_export.EmailMultiAlternatives.send") as send_mock:
        run_export(str(job.id), destination=_fake_destination(), read_page=_read_page)

    job.refresh_from_db()
    assert job.status == "completed"
    send_mock.assert_not_called()


def test_bulk_export_list_endpoint_returns_project_one_off_jobs(
    auth_client, user, organization, workspace
):
    project = _make_project(organization, workspace, name="Primary")
    other_project = _make_project(organization, workspace, name="Other")
    schedule = ExportSchedule.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        interval="hourly",
        encrypted_credentials=b"enc",
    )
    completed_job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        status="completed",
        row_count=42,
    )
    BulkExportJob.objects.create(
        project=project,
        created_by=user,
        schedule=schedule,
        row_type="traces",
        format="csv",
        status="completed",
        row_count=10,
    )
    BulkExportJob.objects.create(
        project=other_project,
        created_by=user,
        row_type="spans",
        format="parquet",
        status="completed",
        row_count=5,
    )
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    list_resp = auth_client.get(
        "/tracer/bulk-exports/",
        {"project_id": str(project.id)},
        **headers,
    )
    assert list_resp.status_code == 200, list_resp.content
    jobs = list_resp.json()["jobs"]
    assert [j["id"] for j in jobs] == [str(completed_job.id)]
    assert jobs[0]["row_count"] == 42
    assert jobs[0]["status"] == "completed"

    # Existing column-catalog query with row_type remains unchanged.
    with patch(
        "tracer.views.bulk_export.get_export_columns",
        return_value=[{"id": "trace_id"}],
    ):
        cols_resp = auth_client.get(
            "/tracer/bulk-exports/",
            {"project_id": str(project.id), "row_type": "traces"},
            **headers,
        )
    assert cols_resp.status_code == 200, cols_resp.content
    assert cols_resp.json() == {"fields": [{"id": "trace_id"}]}


def test_bulk_export_list_excludes_deleted_schedule_customer_destination_job(
    auth_client, user, organization, workspace
):
    project = _make_project(organization, workspace)
    one_off_job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        status="completed",
        row_count=3,
    )
    # Deleting a schedule nulls the link; the job keeps its destination snapshot.
    BulkExportJob.objects.create(
        project=project,
        created_by=user,
        schedule=None,
        destination={
            "type": "s3",
            "bucket": "customer-bucket",
            "prefix": "archive",
            "region": "us-east-1",
        },
        row_type="traces",
        format="csv",
        status="completed",
        row_count=7,
    )

    response = auth_client.get(
        "/tracer/bulk-exports/",
        {"project_id": str(project.id)},
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    assert response.status_code == 200, response.content
    assert [job["id"] for job in response.json()["jobs"]] == [str(one_off_job.id)]
