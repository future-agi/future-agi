"""One-shot exports and whether the installation can store private export files.

The export button and the public API start the same job, which stores its file
at the very end. Both ask the job's own storage question first, so nothing is
queued, read or recorded for an export that cannot finish.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditAction, AuditLog
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.models.bulk_export import BulkExportJob
from tracer.services.export_destination import (
    PRIVATE_EXPORT_PREFIX,
    ExportConfigurationError,
)
from tracer.services.export_storage import get_export_destination
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)

pytestmark = pytest.mark.django_db

NO_PRIVATE_BUCKET = (
    "This installation cannot store private export files. Exports need a private "
    "storage bucket (PRIVATE_STORAGE_BUCKET) that is separate from the upload "
    "bucket."
)
OTHER_STORAGE = (
    "This installation cannot store private export files. "
    "Exports need S3, MinIO or Google Cloud Storage."
)

# (backend, PRIVATE_STORAGE_BUCKET, ALLOW_INSECURE_GCS_SINGLE_BUCKET, reason)
REFUSED = [
    pytest.param("gcs", "", False, NO_PRIVATE_BUCKET, id="gcs-no-private-bucket"),
    # The override puts private files in the public upload bucket.
    pytest.param("gcs", "", True, NO_PRIVATE_BUCKET, id="gcs-single-bucket"),
    pytest.param("gcs", "Content", False, NO_PRIVATE_BUCKET, id="gcs-upload-bucket"),
    pytest.param("azure", "content-private", False, OTHER_STORAGE, id="other"),
]
ACCEPTED = [
    pytest.param("s3", "", id="s3"),
    pytest.param("minio", "", id="minio"),
    pytest.param("gcs", "content-private", id="gcs"),
]


@pytest.fixture
def storage(settings):
    def configure(backend, private_bucket, single_bucket=False):
        settings.STORAGE_BACKEND = backend
        settings.UPLOAD_BUCKET_NAME = "content"
        settings.PRIVATE_STORAGE_BUCKET = private_bucket
        settings.ALLOW_INSECURE_GCS_SINGLE_BUCKET = single_bucket

    return configure


def _start_in_app(client, project):
    """The request the export button sends (BulkExportButton.jsx)."""
    return client.post(
        "/tracer/bulk-exports/",
        {
            "project_id": str(project.id),
            "row_type": "traces",
            "filters": {"filters": [], "attribute_keys": []},
            "format": "csv",
        },
        format="json",
    )


def _start_public(client, project):
    now = timezone.now()
    return client.post(
        f"/tracer/public/v1/projects/{project.id}/exports/",
        {"from": (now - timedelta(hours=1)).isoformat(), "to": now.isoformat()},
        format="json",
    )


def _assert_refused(response, reason):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.json()
    assert ApiErrorResponseSerializer(data=body).is_valid()
    assert body["code"] == "export_storage_unavailable"
    assert body["detail"] == reason


@pytest.mark.parametrize(("backend", "bucket", "single", "reason"), REFUSED)
def test_app_export_is_refused_before_a_job_exists(
    auth_client, observe_project, storage, backend, bucket, single, reason
):
    storage(backend, bucket, single)

    _assert_refused(_start_in_app(auth_client, observe_project), reason)

    assert not BulkExportJob.objects.filter(project=observe_project).exists()


def test_a_retry_is_refused_before_a_job_exists(
    auth_client, user, observe_project, storage
):
    failed = BulkExportJob.objects.create(
        project=observe_project,
        created_by=user,
        row_type="traces",
        filters={"filters": [], "attribute_keys": []},
        status="failed",
    )
    storage("gcs", "")

    response = auth_client.post(
        f"/tracer/bulk-exports/{failed.id}/retry/", {}, format="json"
    )

    _assert_refused(response, NO_PRIVATE_BUCKET)
    assert BulkExportJob.objects.get(project=observe_project) == failed


@pytest.mark.parametrize(("backend", "bucket"), ACCEPTED)
def test_app_export_is_queued(auth_client, observe_project, storage, backend, bucket):
    storage(backend, bucket)

    response = _start_in_app(auth_client, observe_project)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    job = BulkExportJob.objects.get(project=observe_project)
    assert response.json()["id"] == str(job.id)


@pytest.mark.parametrize(("backend", "bucket", "single", "reason"), REFUSED)
def test_public_export_is_refused_before_a_job_exists(
    storage, backend, bucket, single, reason
):
    storage(backend, bucket, single)
    org, ws, user, project = _make_tenant("export-store")
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    _assert_refused(_start_public(client, project), reason)

    assert not BulkExportJob.objects.filter(project=project).exists()
    assert not AuditLog.objects.filter(
        organization_id=org.id, action=AuditAction.EXPORT_REQUESTED
    ).exists()


@pytest.mark.parametrize(("backend", "bucket"), ACCEPTED)
def test_public_export_is_queued(storage, backend, bucket):
    storage(backend, bucket)
    org, ws, user, project = _make_tenant("export-store")
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    response = _start_public(client, project)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    job = BulkExportJob.objects.get(project=project)
    assert response.json() == {"id": str(job.id), "status": "queued"}


def test_a_project_the_caller_cannot_see_stays_not_found(auth_client, storage):
    storage("gcs", "")

    response = _start_in_app(auth_client, SimpleNamespace(id=uuid.uuid4()))

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content


@pytest.mark.parametrize(("backend", "bucket", "single", "reason"), REFUSED)
def test_a_job_is_refused_too_when_it_stores_its_file(
    storage, backend, bucket, single, reason
):
    """The settings may change between the click and the upload."""
    storage(backend, bucket, single)

    with (
        patch("tfc.utils.storage_client.get_storage_client") as get_client,
        pytest.raises(ExportConfigurationError, match="Configure"),
    ):
        get_export_destination().write(f"{PRIVATE_EXPORT_PREFIX}job.csv", b"a\n")

    get_client.assert_not_called()
