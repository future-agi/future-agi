"""The in-app and public export starts share one concurrency cap."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client
from model_hub.models.ai_model import AIModel
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.models.project import Project
from tracer.services.bulk_export import (
    EXPORT_CAP_MESSAGE,
    EXPORT_ORG_CAP_MESSAGE,
    QUEUED_JOB_TIMEOUT_SECONDS,
)
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)

pytestmark = pytest.mark.django_db

IN_APP_DELAY = "tracer.views.bulk_export.process_bulk_export.delay"
PUBLIC_DELAY = "tracer.tasks.bulk_export.process_bulk_export.delay"
_S3_DESTINATION = {
    "type": "s3",
    "bucket": "export-test",
    "prefix": "archive",
    "region": "us-east-1",
}


def _project(org, ws, name: str) -> Project:
    return Project.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _seed(
    project, user, count: int, *, state: str = "queued", **extra
) -> list[BulkExportJob]:
    return [
        BulkExportJob.objects.create(
            project=project,
            created_by=user,
            row_type="traces",
            status=state,
            **extra,
        )
        for _ in range(count)
    ]


def _in_app_start(client, project, capture):
    with patch(IN_APP_DELAY) as delay, capture(execute=True):
        resp = client.post(
            "/tracer/bulk-exports/",
            {
                "project_id": str(project.id),
                "row_type": "traces",
                "filters": {"filters": [], "attribute_keys": []},
                "format": "csv",
            },
            format="json",
        )
    return resp, delay


def _public_start(client, project, capture):
    now = timezone.now()
    with patch(PUBLIC_DELAY) as delay, capture(execute=True):
        resp = client.post(
            f"/tracer/public/v1/projects/{project.id}/exports/",
            {
                "from": (now - timedelta(days=1)).isoformat(),
                "to": now.isoformat(),
                "format": "csv",
            },
            format="json",
        )
    return resp, delay


def _assert_capped(resp, delay, message: str) -> None:
    assert resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS, resp.content
    body = resp.json()
    assert body["code"] == "export_limit"
    assert body["message"] == message
    assert body["result"] == message
    delay.assert_not_called()


def test_in_app_start_past_the_project_cap_is_refused(
    django_capture_on_commit_callbacks,
):
    org, ws, user, project = _make_tenant("cap-project")
    _seed(project, user, 2)
    _seed(project, user, 1, state="running")

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    _assert_capped(resp, delay, EXPORT_CAP_MESSAGE)
    assert BulkExportJob.objects.filter(project=project).count() == 3


def test_in_app_start_past_the_org_cap_is_refused(
    django_capture_on_commit_callbacks,
):
    org, ws, user, project = _make_tenant("cap-org")
    other_ws = Workspace.no_workspace_objects.create(
        name=f"cap-org-ws-{uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=False,
        created_by=user,
    )
    _seed(project, user, 2)
    for target_ws in (ws, ws, other_ws, other_ws):
        _seed(_project(org, target_ws, "cap-org-other"), user, 2)

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    _assert_capped(resp, delay, EXPORT_ORG_CAP_MESSAGE)
    assert BulkExportJob.objects.filter(project__organization=org).count() == 10


def test_in_app_start_under_the_cap_is_queued(django_capture_on_commit_callbacks):
    org, ws, user, project = _make_tenant("cap-under")
    _seed(project, user, 1)
    _seed(project, user, 1, state="running")

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    assert BulkExportJob.objects.filter(project=project).count() == 3
    delay.assert_called_once_with(resp.json()["id"])


def test_stale_queued_job_is_expired_and_stops_counting(
    django_capture_on_commit_callbacks,
):
    org, ws, user, project = _make_tenant("cap-stale")
    stale, *_ = _seed(project, user, 3)
    BulkExportJob.objects.filter(pk=stale.pk).update(
        created_at=timezone.now() - timedelta(seconds=QUEUED_JOB_TIMEOUT_SECONDS + 60)
    )

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    stale.refresh_from_db()
    assert stale.status == "failed"
    assert stale.error == "Export queue wait timed out. Please retry."
    delay.assert_called_once()


def test_scheduled_and_destination_jobs_do_not_count(
    django_capture_on_commit_callbacks,
):
    org, ws, user, project = _make_tenant("cap-scheduled")
    schedule = ExportSchedule.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        filters={"filters": []},
        interval="hourly",
        destination=dict(_S3_DESTINATION),
        encrypted_credentials=b"encrypted-fixture",
        enabled=True,
    )
    _seed(project, user, 3, schedule=schedule)
    _seed(project, user, 3, state="running", destination=dict(_S3_DESTINATION))

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    delay.assert_called_once()


def test_finished_jobs_do_not_count(django_capture_on_commit_callbacks):
    org, ws, user, project = _make_tenant("cap-finished")
    _seed(project, user, 2, state="completed")
    _seed(project, user, 1, state="failed")

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    delay.assert_called_once()


def test_public_jobs_count_against_an_in_app_start(
    django_capture_on_commit_callbacks,
):
    org, ws, user, project = _make_tenant("cap-public-first")
    _seed(project, user, 2)
    public = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))
    resp, _ = _public_start(public, project, django_capture_on_commit_callbacks)
    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content

    resp, delay = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )

    _assert_capped(resp, delay, EXPORT_CAP_MESSAGE)
    assert BulkExportJob.objects.filter(project=project).count() == 3


def test_in_app_jobs_count_against_a_public_start(
    django_capture_on_commit_callbacks,
):
    org, ws, user, project = _make_tenant("cap-app-first")
    _seed(project, user, 2)
    resp, _ = _in_app_start(
        _member_client(org, ws), project, django_capture_on_commit_callbacks
    )
    assert resp.status_code == status.HTTP_202_ACCEPTED, resp.content
    public = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    resp, delay = _public_start(public, project, django_capture_on_commit_callbacks)

    _assert_capped(resp, delay, EXPORT_CAP_MESSAGE)
    assert BulkExportJob.objects.filter(project=project).count() == 3


def test_public_start_past_the_cap_is_refused(django_capture_on_commit_callbacks):
    org, ws, user, project = _make_tenant("cap-public")
    _seed(project, user, 3)
    public = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    resp, delay = _public_start(public, project, django_capture_on_commit_callbacks)

    _assert_capped(resp, delay, EXPORT_CAP_MESSAGE)
    assert BulkExportJob.objects.filter(project=project).count() == 3
