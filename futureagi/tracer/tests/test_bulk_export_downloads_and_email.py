"""Tests for background export emails and the project Downloads jobs."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user, _member_client
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.models.project import Project
from tracer.serializers.bulk_export import (
    BulkExportColumnSerializer,
    BulkExportListResponseSerializer,
    BulkExportStatusSerializer,
)
from tracer.services.bulk_export import (
    EXPORT_TIMED_OUT_MESSAGE,
    QUEUED_JOB_TIMEOUT_SECONDS,
    ExportLimitReached,
    ExportPage,
    run_export,
)
from tracer.services.export_destination import ExportConfigurationError
from tracer.views.bulk_export import BulkExportCreateView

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


def test_bulk_export_list_responses_match_the_declared_contract(
    auth_client, user, organization, workspace
):
    schema = BulkExportCreateView.get._swagger_auto_schema
    assert schema["responses"][200] is BulkExportListResponseSerializer
    declared = BulkExportListResponseSerializer().fields
    assert set(declared) == {"jobs", "fields"}
    assert not any(field.required for field in declared.values())

    project = _make_project(organization, workspace)
    BulkExportJob.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        status="completed",
    )
    query = {"project_id": str(project.id)}
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    for key, params, item_serializer in (
        ("jobs", query, BulkExportStatusSerializer),
        ("fields", {**query, "row_type": "traces"}, BulkExportColumnSerializer),
    ):
        response = auth_client.get("/tracer/bulk-exports/", params, **headers)
        assert response.status_code == 200, response.content
        payload = response.json()
        assert set(payload) == {key}
        assert payload[key]
        for item in payload[key]:
            assert set(item) == set(item_serializer().fields)
        serializer = BulkExportListResponseSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors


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


def test_exports_are_listed_and_read_by_the_member_who_started_them(
    auth_client, user, organization, workspace
):
    project = _make_project(organization, workspace)
    job = BulkExportJob.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        status="completed",
        row_count=3,
    )
    member_client = _member_client(organization, workspace)
    list_query = {"project_id": str(project.id)}
    detail_url = f"/tracer/bulk-exports/{job.id}/"

    with patch(
        "tracer.views.bulk_export.get_export_destination",
        return_value=_fake_destination(),
    ) as get_destination:
        member_list = member_client.get("/tracer/bulk-exports/", list_query)
        member_detail = member_client.get(detail_url)
        get_destination.assert_not_called()
        own_list = auth_client.get("/tracer/bulk-exports/", list_query)
        own_detail = auth_client.get(detail_url)

    # The member opens the same project, and sees none of its exports.
    assert member_list.status_code == 200, member_list.content
    assert member_list.json()["jobs"] == []
    assert member_detail.status_code == 404, member_detail.content
    assert [item["id"] for item in own_list.json()["jobs"]] == [str(job.id)]
    assert own_detail.status_code == 200, own_detail.content
    assert (
        own_detail.json()["download_url"] == "https://downloads.example.test/signed.csv"
    )


def _one_off_job(project, user, **extra):
    return BulkExportJob.objects.create(
        project=project, created_by=user, row_type="traces", format="csv", **extra
    )


def _run_failing_export(job, error):
    run_export(
        str(job.id),
        destination=_fake_destination(),
        read_page=MagicMock(side_effect=error),
    )
    job.refresh_from_db()
    assert job.status == "failed"


def test_failed_one_off_export_emails_the_requester_once(
    user, organization, workspace, settings, mailoutbox
):
    settings.APP_BASE_URL = "https://app.example.test"
    project = _make_project(organization, workspace, name="Prod <Observe>")
    job = _one_off_job(project, user)

    _run_failing_export(job, ExportLimitReached(EXPORT_TIMED_OUT_MESSAGE))
    # A second delivery of the same job finds it settled.
    run_export(str(job.id), destination=_fake_destination(), read_page=MagicMock())

    assert len(mailoutbox) == 1
    message = mailoutbox[0]
    assert message.to == [user.email]
    assert message.subject == f"Your traces export failed ({project.name})"
    downloads = f"https://app.example.test/dashboard/observe/{project.id}/downloads"
    assert downloads in message.body
    assert EXPORT_TIMED_OUT_MESSAGE in message.body
    html_body = message.alternatives[0][0]
    assert downloads in html_body
    assert "Prod &lt;Observe&gt;" in html_body
    assert "<Observe>" not in html_body


@pytest.mark.parametrize(
    "error",
    [
        ValueError("detail-needle"),
        ExportConfigurationError("detail-needle"),
    ],
)
def test_failure_email_leaves_other_reasons_out(
    user, organization, workspace, mailoutbox, error
):
    job = _one_off_job(_make_project(organization, workspace), user)

    _run_failing_export(job, error)

    assert len(mailoutbox) == 1
    message = mailoutbox[0]
    assert "Please start the export again." in message.body
    for text in (message.subject, message.body, message.alternatives[0][0]):
        assert "detail-needle" not in text


def test_export_that_waited_too_long_in_the_queue_emails_the_requester(
    user, organization, workspace, mailoutbox
):
    job = _one_off_job(_make_project(organization, workspace), user)
    BulkExportJob.objects.filter(pk=job.pk).update(
        created_at=timezone.now() - timedelta(seconds=QUEUED_JOB_TIMEOUT_SECONDS + 60)
    )
    read_page = MagicMock()

    run_export(str(job.id), destination=_fake_destination(), read_page=read_page)

    job.refresh_from_db()
    assert job.status == "failed"
    read_page.assert_not_called()
    assert [message.to for message in mailoutbox] == [[user.email]]


def test_failure_email_error_keeps_the_failed_job(user, organization, workspace):
    job = _one_off_job(_make_project(organization, workspace), user)

    with (
        patch(
            "tracer.services.bulk_export.EmailMultiAlternatives.send",
            side_effect=RuntimeError(f"rejected {user.email}"),
        ),
        patch("tracer.services.bulk_export.logger.warning") as warning,
    ):
        _run_failing_export(job, ExportLimitReached(EXPORT_TIMED_OUT_MESSAGE))

    assert job.error == EXPORT_TIMED_OUT_MESSAGE
    warning.assert_called_once_with(
        "bulk_export_email_notification_failed",
        job_id=str(job.id),
        error_class="RuntimeError",
    )


def test_failed_scheduled_or_customer_destination_export_sends_no_email(
    user, organization, workspace, mailoutbox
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

    for extra in (
        {"schedule": schedule},
        {"destination": {"type": "s3", "bucket": "customer-bucket"}},
    ):
        _run_failing_export(_one_off_job(project, user, **extra), ValueError("page"))

    assert mailoutbox == []


def test_failure_email_needs_a_requester_who_can_open_the_project(
    user, organization, workspace, mailoutbox
):
    project = _make_project(organization, workspace)
    User.objects.filter(pk=user.pk).update(is_active=False)

    for requester in (user, None):
        _run_failing_export(_one_off_job(project, requester), ValueError("page"))

    assert mailoutbox == []


def test_failure_email_is_not_sent_for_a_deleted_project(
    user, organization, workspace, mailoutbox
):
    project = _make_project(organization, workspace)
    job = _one_off_job(project, user)
    Project.no_workspace_objects.filter(pk=project.pk).update(deleted=True)

    _run_failing_export(job, ValueError("page"))

    assert mailoutbox == []


@pytest.mark.parametrize("state", [{"deleted": True}, {"is_active": False}])
def test_failure_email_is_not_sent_for_a_closed_workspace(
    user, organization, workspace, mailoutbox, state
):
    job = _one_off_job(_make_project(organization, workspace), user)
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(**state)

    _run_failing_export(job, ValueError("page"))

    assert mailoutbox == []


@pytest.mark.parametrize("in_default_workspace", [True, False])
def test_failure_email_for_a_project_without_a_workspace_needs_the_default_one(
    user, organization, workspace, mailoutbox, in_default_workspace
):
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace", organization=organization, created_by=user
    )
    member = _make_workspace_user(
        organization,
        workspace if in_default_workspace else other_workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="export-member",
    )
    project = _make_project(organization, None)
    # Saving assigns the bound workspace; an update leaves the row without one.
    Project.no_workspace_objects.filter(pk=project.pk).update(workspace=None)
    project.refresh_from_db()
    assert project.workspace_id is None
    assert member.can_access_workspace(workspace) is in_default_workspace

    _run_failing_export(_one_off_job(project, member), ValueError("page"))

    recipients = [message.to for message in mailoutbox]
    assert recipients == ([[member.email]] if in_default_workspace else [])
