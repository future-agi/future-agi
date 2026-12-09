"""Public, API-key bulk trace export: start one, poll it, fetch the file URL.

``POST /tracer/public/v1/projects/<project_id>/exports/`` queues a job through
the same service and task the Observe export uses;
``GET .../exports/<export_id>/`` reports it. Both are project scoped and
answer 404 for a project outside the key's organization before the body.
"""

import re
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditLog
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.bulk_export import BulkExportJob
from tracer.models.project import Project
from tracer.tests.test_public_api_viewer_write import (
    _mint,
    project,  # noqa: F401
    viewer,  # noqa: F401
)

BASE = "/tracer/public/v1/projects"
AUDIT_ACTION = "tracer.export_requested"
DOWNLOAD_URL = "https://downloads.example.test/private-observe-exports/job.csv"

pytestmark = pytest.mark.django_db


def _window(days=1):
    end = timezone.now() - timedelta(hours=1)
    return {"from": (end - timedelta(days=days)).isoformat(), "to": end.isoformat()}


def _start(client, target, **body):
    return client.post(
        f"{BASE}/{target.id}/exports/", {**_window(), **body}, format="json"
    )


def _poll(client, target, export_id):
    return client.get(f"{BASE}/{target.id}/exports/{export_id}/")


@pytest.fixture
def write_key(user, organization, workspace):
    return _mint(user, organization, workspace)


@pytest.fixture
def read_key(user, organization, workspace):
    return _mint(user, organization, workspace, scope="observe:read")


@pytest.fixture
def queue():
    """The existing export task, with its enqueue patched out."""
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay") as delay:
        yield delay


def _job(target, user, **fields):
    return BulkExportJob.objects.create(
        project=target, created_by=user, row_type="traces", **fields
    )


def _sibling(organization, workspace, name="Sibling"):
    return Project.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def schedule(user, project):  # noqa: F811
    from tracer.models.export_schedule import ExportSchedule

    return ExportSchedule.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        interval="hourly",
        destination={},
        encrypted_credentials=b"sealed",
    )


CUSTOMER_DESTINATION = {"type": "s3", "bucket": "customer-bucket"}


class TestStart:
    def test_write_key_creates_and_queues_through_the_export_task(
        self,
        write_key,
        project,  # noqa: F811
        queue,
        django_capture_on_commit_callbacks,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = _start(
                write_key.client, project, format="csv", fields=["created_at"]
            )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        body = response.json()
        assert set(body) == {"id", "status"}
        assert body["status"] == "queued"
        job = BulkExportJob.objects.get(pk=body["id"])
        assert job.project_id == project.id
        assert job.row_type == "traces"
        assert job.format == "csv"
        assert job.fields == ["created_at"]
        queue.assert_called_once_with(str(job.id))

    def test_window_becomes_a_created_at_filter_of_the_job(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        response = _start(write_key.client, project)

        job = BulkExportJob.objects.get(pk=response.json()["id"])
        columns = [item["column_id"] for item in job.filters["filters"]]
        assert columns == ["created_at"]

    def test_read_only_key_cannot_start(
        self,
        read_key,
        project,  # noqa: F811
        queue,
    ):
        response = _start(read_key.client, project)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not BulkExportJob.objects.filter(project=project).exists()
        queue.assert_not_called()

    def test_viewer_key_cannot_start(
        self,
        viewer,  # noqa: F811
        organization,
        workspace,
        project,  # noqa: F811
        queue,
    ):
        key = _mint(viewer, organization, workspace)

        response = _start(key.client, project)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not BulkExportJob.objects.filter(project=project).exists()
        queue.assert_not_called()

    def test_window_over_the_cap_is_a_400(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        assert _start(write_key.client, project, **_window(31)).status_code == 202
        response = _start(write_key.client, project, **_window(32))

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert BulkExportJob.objects.filter(project=project).count() == 1

    @pytest.mark.parametrize("missing", ["from", "to"])
    def test_window_is_required(
        self,
        write_key,
        project,  # noqa: F811
        queue,
        missing,
    ):
        body = _window()
        body.pop(missing)

        response = write_key.client.post(
            f"{BASE}/{project.id}/exports/", body, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_unknown_field_is_a_400(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        response = _start(write_key.client, project, destination={"bucket": "x"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not BulkExportJob.objects.filter(project=project).exists()

    def test_unknown_export_column_is_a_400(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        response = _start(write_key.client, project, fields=["no_such_column"])

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_concurrency_cap_is_a_429(
        self,
        write_key,
        user,
        project,  # noqa: F811
        queue,
    ):
        for state in ("queued", "running", "queued"):
            _job(project, user, status=state)

        response = _start(write_key.client, project)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert BulkExportJob.objects.filter(project=project).count() == 3
        queue.assert_not_called()

    def test_finished_exports_do_not_count_against_the_cap(
        self,
        write_key,
        user,
        project,  # noqa: F811
        queue,
    ):
        for state in ("completed", "failed", "completed"):
            _job(project, user, status=state)

        assert _start(write_key.client, project).status_code == 202


class TestFieldsAndCompression:
    def test_poll_shows_the_fields_and_compression_it_started_with(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        started = _start(
            write_key.client,
            project,
            format="csv",
            fields=["created_at"],
            compression="gzip",
        )
        assert started.status_code == status.HTTP_202_ACCEPTED, started.content

        response = _poll(write_key.client, project, started.json()["id"])

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["fields"] == ["created_at"]
        assert body["compression"] == "gzip"
        assert set(body) == {
            "id",
            "status",
            "created_at",
            "finished_at",
            "row_count",
            "download_url",
            "error",
            "fields",
            "compression",
        }

    def test_poll_of_a_default_start_shows_no_fields_and_no_compression(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        started = _start(write_key.client, project)
        assert started.status_code == status.HTTP_202_ACCEPTED, started.content

        body = _poll(write_key.client, project, started.json()["id"]).json()

        assert body["fields"] == []
        assert body["compression"] == "none"

    def test_empty_fields_list_starts_with_the_default_columns(
        self,
        write_key,
        project,  # noqa: F811
        queue,
        django_capture_on_commit_callbacks,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = _start(write_key.client, project, fields=[])

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        job = BulkExportJob.objects.get(pk=response.json()["id"])
        assert job.fields == []
        queue.assert_called_once_with(str(job.id))

    def test_empty_fields_list_is_documented_as_all_columns(self):
        from tracer.serializers.public_query import PublicExportRequestSerializer

        help_text = PublicExportRequestSerializer().fields["fields"].help_text

        assert "empty" in help_text

    def test_parquet_without_compression_starts(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        response = _start(write_key.client, project, format="parquet")

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        job = BulkExportJob.objects.get(pk=response.json()["id"])
        assert (job.format, job.compression) == ("parquet", "none")

    def test_parquet_with_gzip_is_refused_naming_the_supported_choice(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        accepted = _start(write_key.client, project, format="parquet")
        assert accepted.status_code == status.HTTP_202_ACCEPTED, accepted.content
        BulkExportJob.objects.all().delete()
        queue.reset_mock()

        response = _start(
            write_key.client, project, format="parquet", compression="gzip"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        text = response.content.decode().lower()
        assert "parquet" in text
        assert "none" in text
        assert not BulkExportJob.objects.filter(project=project).exists()
        queue.assert_not_called()

    @pytest.mark.parametrize("compression", ["none", "gzip"])
    def test_csv_keeps_both_compression_choices(
        self,
        write_key,
        project,  # noqa: F811
        queue,
        compression,
    ):
        response = _start(
            write_key.client, project, format="csv", compression=compression
        )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        job = BulkExportJob.objects.get(pk=response.json()["id"])
        assert (job.format, job.compression) == ("csv", compression)


class TestScope:
    @pytest.fixture
    def foreign(self):
        other_org = Organization.objects.create(name="Other Export Org")
        other_user = User.objects.create_user(
            email=f"ex-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
        )
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_user,
        )
        foreign = Project.no_workspace_objects.create(
            name=f"Foreign {uuid.uuid4().hex[:8]}",
            organization=other_org,
            workspace=other_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        return foreign, other_user

    def test_project_of_another_organization_is_a_404(
        self,
        write_key,
        read_key,
        foreign,
        project,  # noqa: F811
        queue,
    ):
        other_project, other_user = foreign
        assert _start(write_key.client, project).status_code == 202
        job = _job(other_project, other_user)

        assert _start(write_key.client, other_project).status_code == 404
        assert _poll(read_key.client, other_project, job.id).status_code == 404
        # The window and the body are never read before the project.
        bad = write_key.client.post(
            f"{BASE}/{other_project.id}/exports/", {"nope": 1}, format="json"
        )
        assert bad.status_code == status.HTTP_404_NOT_FOUND
        assert (
            not BulkExportJob.objects.filter(project=other_project)
            .exclude(pk=job.pk)
            .exists()
        )

    def test_export_of_another_project_is_a_404(
        self,
        write_key,
        read_key,
        user,
        organization,
        workspace,
        project,  # noqa: F811
        queue,
    ):
        sibling = Project.no_workspace_objects.create(
            name=f"Sibling {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        own = _job(project, user)
        other = _job(sibling, user)

        assert _poll(read_key.client, project, own.id).status_code == 200
        assert _poll(read_key.client, project, other.id).status_code == 404
        assert _poll(read_key.client, project, uuid.uuid4()).status_code == 404


class TestPoll:
    def test_read_only_key_can_poll(
        self,
        read_key,
        user,
        project,  # noqa: F811
    ):
        job = _job(project, user, status="running", row_count=7)

        response = _poll(read_key.client, project, job.id)

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert set(body) == {
            "id",
            "status",
            "created_at",
            "finished_at",
            "row_count",
            "download_url",
            "error",
            "fields",
            "compression",
        }
        assert body["id"] == str(job.id)
        assert body["status"] == "running"
        assert body["row_count"] == 7
        assert body["finished_at"] is None

    @pytest.mark.parametrize("state", ["queued", "running", "failed"])
    def test_download_url_only_when_done(
        self,
        read_key,
        user,
        project,  # noqa: F811
        state,
    ):
        job = _job(project, user, status=state, file_location="exports/job.csv")

        with patch(
            "tracer.services.export_destination.StorageExportDestination.url",
            return_value=DOWNLOAD_URL,
        ):
            body = _poll(read_key.client, project, job.id).json()

        assert body["download_url"] is None

    def test_download_url_when_completed(
        self,
        read_key,
        user,
        project,  # noqa: F811
    ):
        job = _job(
            project,
            user,
            status="completed",
            file_location="exports/job.csv",
            finished_at=timezone.now(),
            row_count=3,
        )

        with patch(
            "tracer.services.export_destination.StorageExportDestination.url",
            return_value=DOWNLOAD_URL,
        ):
            body = _poll(read_key.client, project, job.id).json()

        assert body["download_url"] == DOWNLOAD_URL
        assert body["finished_at"] is not None
        assert body["error"] is None

    def test_failed_export_shows_a_fixed_message_only(
        self,
        read_key,
        user,
        project,  # noqa: F811
    ):
        job = _job(
            project,
            user,
            status="failed",
            error="boto3 ClientError at s3://secret-bucket/key",
        )

        response = _poll(read_key.client, project, job.id)

        body = response.json()
        assert body["error"]
        assert "secret-bucket" not in response.content.decode()
        assert "boto3" not in response.content.decode()


class TestAudit:
    def test_one_row_with_ids_window_and_format_only(
        self,
        write_key,
        user,
        project,  # noqa: F811
        queue,
    ):
        window = _window()
        response = _start(
            write_key.client, project, format="csv", fields=["created_at"], **window
        )

        rows = AuditLog.objects.filter(action=AUDIT_ACTION)
        assert rows.count() == 1
        row = rows.get()
        assert row.organization_id == project.organization_id
        assert row.actor_id == user.id
        assert row.target_id == project.id
        assert set(row.metadata) <= {
            "source",
            "project_id",
            "workspace_id",
            "api_key_id",
            "export_id",
            "from",
            "to",
            "format",
        }
        assert row.metadata["export_id"] == response.json()["id"]
        assert row.metadata["project_id"] == str(project.id)
        assert row.metadata["api_key_id"] == str(write_key.row.pk)
        assert row.metadata["format"] == "csv"
        assert "created_at" not in str(row.metadata)

    def test_refused_start_writes_no_audit_row(
        self,
        read_key,
        project,  # noqa: F811
        queue,
    ):
        _start(read_key.client, project)

        assert not AuditLog.objects.filter(action=AUDIT_ACTION).exists()


class TestDefaultStorageJobsOnly:
    """Only unscheduled exports to the default storage are read through it."""

    def test_scheduled_and_customer_destination_jobs_are_a_404(
        self,
        read_key,
        user,
        project,  # noqa: F811
        schedule,
    ):
        done = {
            "status": "completed",
            "file_location": "exports/job.csv",
            "finished_at": timezone.now(),
        }
        scheduled = _job(project, user, schedule=schedule, **done)
        customer = _job(
            project,
            user,
            destination=CUSTOMER_DESTINATION,
            encrypted_credentials=b"sealed",
            **done,
        )

        with patch(
            "tracer.services.export_destination.get_export_destination"
        ) as resolve:
            resolve.return_value.url.return_value = DOWNLOAD_URL
            codes = [
                _poll(read_key.client, project, job.id).status_code
                for job in (scheduled, customer)
            ]

        assert codes == [404, 404]
        resolve.assert_not_called()

    def test_one_shot_job_started_in_the_app_is_visible(
        self,
        read_key,
        user,
        project,  # noqa: F811
    ):
        # The same project's traces, on the default storage: a key on the
        # project can already read them through the trace routes.
        job = _job(project, user, status="running")

        response = _poll(read_key.client, project, job.id)

        assert response.status_code == status.HTTP_200_OK, response.content


class TestRealStarts:
    """A job a real start creates is the one the poll and the cap read."""

    def test_an_export_started_here_can_be_polled(
        self,
        write_key,
        read_key,
        project,  # noqa: F811
        queue,
    ):
        export_id = _start(write_key.client, project).json()["id"]

        response = _poll(read_key.client, project, export_id)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["status"] == "queued"

    def test_three_real_starts_hold_the_project_cap(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        responses = [_start(write_key.client, project) for _ in range(4)]

        assert [response.status_code for response in responses] == [202, 202, 202, 429]
        assert responses[-1].json()["code"] == "export_limit"


class TestCap:
    ORG_CAP = 10

    def test_organization_wide_cap_is_a_429(
        self,
        write_key,
        user,
        organization,
        workspace,
        project,  # noqa: F811
        queue,
    ):
        # Two active exports in each of five projects: no project is at its
        # own cap, the organization is at its cap.
        targets = [project] + [_sibling(organization, workspace) for _ in range(4)]
        for target in targets:
            for state in ("queued", "running"):
                _job(target, user, status=state)

        response = _start(write_key.client, project)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert response.json()["code"] == "export_limit"
        jobs = BulkExportJob.objects.filter(project__organization=organization)
        assert jobs.count() == self.ORG_CAP
        queue.assert_not_called()

    def test_organization_cap_is_a_module_constant(self):
        from tracer.views import public_query

        assert public_query.MAX_ORG_CONCURRENT_EXPORTS == self.ORG_CAP

    def test_scheduled_and_customer_destination_jobs_do_not_count(
        self,
        write_key,
        user,
        project,  # noqa: F811
        schedule,
        queue,
    ):
        for state in ("queued", "running", "queued"):
            _job(project, user, schedule=schedule, status=state)
            _job(
                project,
                user,
                destination=CUSTOMER_DESTINATION,
                encrypted_credentials=b"sealed",
                status=state,
            )

        response = _start(write_key.client, project)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content

    def test_stale_queued_job_does_not_hold_the_cap(
        self,
        write_key,
        user,
        project,  # noqa: F811
        queue,
    ):
        stale = BulkExportJob.objects.filter(
            pk__in=[_job(project, user, status="queued").pk for _ in range(3)]
        )
        stale.update(created_at=timezone.now() - timedelta(minutes=40))

        response = _start(write_key.client, project)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        assert set(stale.values_list("status", flat=True)) == {"failed"}

    def test_start_locks_the_organization_while_it_counts(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            response = _start(write_key.client, project)

        assert response.status_code == status.HTTP_202_ACCEPTED, response.content
        # FOR UPDATE, or FOR NO KEY UPDATE: either one serializes two starts.
        locks = [
            query["sql"]
            for query in captured.captured_queries
            if re.search(r"\bFOR (NO KEY )?UPDATE\b", query["sql"])
        ]
        assert any('"accounts_organization"' in sql for sql in locks), locks


class TestThrottle:
    def test_starts_have_their_own_rate_limit(
        self,
        write_key,
        project,  # noqa: F811
        queue,
        settings,
    ):
        settings.TRACER_PUBLIC_EXPORT_KEY_THROTTLE_RATE = "1/min"

        first = _start(write_key.client, project)
        second = _start(write_key.client, project)

        assert first.status_code == status.HTTP_202_ACCEPTED
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert second.json().get("code") != "export_limit"
        assert BulkExportJob.objects.filter(project=project).count() == 1

    def test_starts_do_not_spend_the_delete_budget(
        self,
        write_key,
        project,  # noqa: F811
        queue,
        settings,
    ):
        settings.TRACER_PUBLIC_TRACE_DELETE_KEY_THROTTLE_RATE = "1/min"
        settings.TRACER_PUBLIC_TRACE_DELETE_ORG_THROTTLE_RATE = "1/min"

        first = _start(write_key.client, project)
        second = _start(write_key.client, project)

        assert (first.status_code, second.status_code) == (202, 202)

    def test_default_start_rate_is_ten_a_minute_per_key(self):
        from tracer.views import public_query

        (throttle,) = public_query.PublicExportStartView.throttle_classes
        assert throttle.scope_name not in (
            public_query.THROTTLE_SCOPE,
            public_query.DELETE_THROTTLE_SCOPE,
        )
        assert throttle.key_rate == ("TRACER_PUBLIC_EXPORT_KEY_THROTTLE_RATE", "10/min")


class TestUnavailableFile:
    @pytest.mark.parametrize("failure", ["raises", "empty"])
    def test_completed_export_without_a_link_says_so(
        self,
        read_key,
        user,
        project,  # noqa: F811
        failure,
    ):
        job = _job(
            project,
            user,
            status="completed",
            file_location="exports/job.csv",
            finished_at=timezone.now(),
        )
        sign = (
            {"side_effect": RuntimeError("signing key missing")}
            if failure == "raises"
            else {"return_value": ""}
        )

        with patch(
            "tracer.services.export_destination.StorageExportDestination.url",
            **sign,
        ):
            response = _poll(read_key.client, project, job.id)

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["download_url"] is None
        assert body["error"] == "Export file is unavailable; start a new export."
        assert "signing key" not in response.content.decode()


class TestValidationErrors:
    def test_unknown_export_column_is_a_plain_400(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        response = _start(write_key.client, project, fields=["no_such_column"])

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["type"] == "validation_error"
        assert "no_such_column" in body["message"]
        assert "details" not in body
        assert "attr" not in body
        assert not BulkExportJob.objects.filter(project=project).exists()

    def test_query_error_names_no_internal_field(
        self,
        write_key,
        project,  # noqa: F811
        queue,
    ):
        from rest_framework.exceptions import ValidationError

        internal = ValidationError(
            {
                "project_id": ["Invalid."],
                "filters": {"0": {"filter_config": ["Unsupported."]}},
            }
        )

        with patch(
            "tracer.serializers.bulk_export.validate_export_query",
            side_effect=internal,
        ):
            response = _start(write_key.client, project)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["type"] == "validation_error"
        assert "details" not in body
        assert "attr" not in body
        content = response.content.decode()
        for name in ("project_id", "filter_config", "filters", "Unsupported"):
            assert name not in content
        assert not BulkExportJob.objects.filter(project=project).exists()


def test_window_help_text_names_the_root_span_start_time():
    from tracer.serializers.public_query import PublicExportRequestSerializer

    fields = PublicExportRequestSerializer().fields
    for name in ("from", "to"):
        assert "root span" in str(fields[name].help_text), name
