"""One-shot exports where the installation cannot store private export files.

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
    StorageExportDestination,
)
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)

pytestmark = pytest.mark.django_db

REFUSAL = (
    "This installation cannot store private export files. "
    "Exports need S3 or MinIO file storage."
)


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


def _assert_refused(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.json()
    assert ApiErrorResponseSerializer(data=body).is_valid()
    assert body["code"] == "export_storage_unavailable"
    assert body["detail"] == REFUSAL


def test_app_export_is_refused_before_a_job_exists(
    auth_client, observe_project, settings
):
    settings.STORAGE_BACKEND = "gcs"

    _assert_refused(_start_in_app(auth_client, observe_project))

    assert not BulkExportJob.objects.filter(project=observe_project).exists()


@pytest.mark.parametrize("backend", ["s3", "minio"])
def test_app_export_is_queued_on_s3_and_minio(
    auth_client, observe_project, settings, backend
):
    settings.STORAGE_BACKEND = backend

    response = _start_in_app(auth_client, observe_project)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    job = BulkExportJob.objects.get(project=observe_project)
    assert response.json()["id"] == str(job.id)


def test_public_export_is_refused_before_a_job_exists(settings):
    settings.STORAGE_BACKEND = "gcs"
    org, ws, user, project = _make_tenant("export-store")
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    _assert_refused(_start_public(client, project))

    assert not BulkExportJob.objects.filter(project=project).exists()
    assert not AuditLog.objects.filter(
        organization_id=org.id, action=AuditAction.EXPORT_REQUESTED
    ).exists()


@pytest.mark.parametrize("backend", ["s3", "minio"])
def test_public_export_is_queued_on_s3_and_minio(settings, backend):
    settings.STORAGE_BACKEND = backend
    org, ws, user, project = _make_tenant("export-store")
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    response = _start_public(client, project)

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    job = BulkExportJob.objects.get(project=project)
    assert response.json() == {"id": str(job.id), "status": "queued"}


def test_a_project_the_caller_cannot_see_stays_not_found(auth_client, settings):
    settings.STORAGE_BACKEND = "gcs"

    response = _start_in_app(auth_client, SimpleNamespace(id=uuid.uuid4()))

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content


def test_a_job_gets_the_same_answer_when_it_stores_its_file(settings):
    settings.STORAGE_BACKEND = "gcs"

    with (
        patch("tfc.utils.storage_client.get_storage_client") as get_client,
        pytest.raises(ExportConfigurationError) as refused,
    ):
        StorageExportDestination().write(f"{PRIVATE_EXPORT_PREFIX}job.csv", b"a\n")

    assert str(refused.value) == REFUSAL
    get_client.assert_not_called()
