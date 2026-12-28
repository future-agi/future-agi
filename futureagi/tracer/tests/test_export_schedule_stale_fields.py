"""Regression tests for export-schedule PATCH and resume with deleted columns."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.develop_annotations import AnnotationsLabels
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.export_schedule import ExportSchedule

pytestmark = pytest.mark.django_db

S3_DESTINATION = {
    "bucket": "my-export-bucket",
    "prefix": "exports",
    "region": "us-east-1",
}
S3_CREDENTIALS = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "example-secret-value",
}
WAREHOUSE_DESTINATION = {
    "type": "bigquery",
    "project_id": "demo-proj",
    "dataset": "demo_ds",
    "table": "demo_tbl",
}


def _create_schedule(auth_client, project_id, fields):
    with patch(
        "tracer.serializers.export_schedule.CredentialManager.encrypt",
        return_value=b"encrypted-credentials",
    ):
        resp = auth_client.post(
            "/tracer/export-schedules/",
            {
                "project_id": str(project_id),
                "row_type": "traces",
                "format": "csv",
                "fields": fields,
                "destination": S3_DESTINATION,
                "credentials": S3_CREDENTIALS,
                "interval": "daily",
            },
            format="json",
        )
    assert resp.status_code == 201, resp.data
    return resp.data["id"]


def _public_api_client(organization, workspace, user) -> APIClient:
    raw_secret = f"secret_{uuid.uuid4().hex}"
    kwargs = {
        "organization": organization,
        "user": user,
        "api_key": f"pq_{uuid.uuid4().hex}",
        "secret_key": raw_secret,
        "name": f"key-full-{uuid.uuid4().hex[:6]}",
        "enabled": True,
        "type": "user",
        "workspace": workspace,
    }
    if any(f.name == "scope" for f in OrgApiKey._meta.get_fields()):
        kwargs["scope"] = "full"
    key_obj = OrgApiKey.objects.create(**kwargs)
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key_obj.api_key,
        HTTP_X_SECRET_KEY=raw_secret,
    )
    return client


def test_patch_pause_resume_interval_and_credentials_succeed_after_label_deleted(
    auth_client, organization, workspace, observe_project
):
    label = AnnotationsLabels.objects.create(
        name=f"tone-{uuid.uuid4().hex[:6]}",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )
    stored_fields = ["trace_id", str(label.id)]
    schedule_id = _create_schedule(auth_client, observe_project.id, stored_fields)

    label.deleted = True
    label.save(update_fields=["deleted"])

    url = f"/tracer/export-schedules/{schedule_id}/"
    pause_resp = auth_client.patch(url, {"enabled": False}, format="json")
    assert pause_resp.status_code == 200, pause_resp.data
    assert pause_resp.data["enabled"] is False
    assert pause_resp.data["fields"] == stored_fields

    resume_resp = auth_client.patch(url, {"enabled": True}, format="json")
    assert resume_resp.status_code == 200, resume_resp.data
    assert resume_resp.data["enabled"] is True

    interval_resp = auth_client.patch(url, {"interval": "hourly"}, format="json")
    assert interval_resp.status_code == 200, interval_resp.data
    assert interval_resp.data["interval"] == "hourly"

    with patch(
        "tracer.serializers.export_schedule.CredentialManager.encrypt",
        return_value=b"rotated-credentials",
    ):
        creds_resp = auth_client.patch(
            url,
            {
                "credentials": {
                    "aws_access_key_id": "AKIAROTATED",
                    "aws_secret_access_key": "rotated-secret-value",
                }
            },
            format="json",
        )
    assert creds_resp.status_code == 200, creds_resp.data
    assert creds_resp.data["fields"] == stored_fields


def test_patch_explicit_fields_rejects_deleted_label_and_accepts_pruned_list(
    auth_client, organization, workspace, observe_project
):
    label = AnnotationsLabels.objects.create(
        name=f"tone-{uuid.uuid4().hex[:6]}",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )
    schedule_id = _create_schedule(
        auth_client, observe_project.id, ["trace_id", str(label.id)]
    )

    label.deleted = True
    label.save(update_fields=["deleted"])

    url = f"/tracer/export-schedules/{schedule_id}/"
    stale_resp = auth_client.patch(
        url, {"fields": ["trace_id", str(label.id)]}, format="json"
    )
    assert stale_resp.status_code == 400
    assert "Unknown export field" in str(stale_resp.data)

    pruned_resp = auth_client.patch(url, {"fields": ["trace_id"]}, format="json")
    assert pruned_resp.status_code == 200, pruned_resp.data
    assert pruned_resp.data["fields"] == ["trace_id"]


def test_patch_pause_succeeds_after_eval_config_soft_deleted(
    auth_client, observe_project, eval_template
):
    eval_cfg = CustomEvalConfig.objects.create(
        name=f"eval-{uuid.uuid4().hex[:6]}",
        project=observe_project,
        eval_template=eval_template,
        config={"threshold": 0.8},
        mapping={"input": "input", "output": "output"},
        filters={},
    )
    schedule_id = _create_schedule(
        auth_client, observe_project.id, ["trace_id", str(eval_cfg.id)]
    )

    eval_cfg.deleted = True
    eval_cfg.save(update_fields=["deleted"])

    resp = auth_client.patch(
        f"/tracer/export-schedules/{schedule_id}/",
        {"enabled": False},
        format="json",
    )
    assert resp.status_code == 200, resp.data
    assert resp.data["enabled"] is False


def test_public_resume_succeeds_with_deleted_label_and_checks_warehouse_format(
    auth_client, organization, workspace, user, observe_project
):
    label = AnnotationsLabels.objects.create(
        name=f"tone-{uuid.uuid4().hex[:6]}",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )
    schedule_id = _create_schedule(
        auth_client, observe_project.id, ["trace_id", str(label.id)]
    )
    ExportSchedule.objects.filter(pk=schedule_id).update(enabled=False)

    label.deleted = True
    label.save(update_fields=["deleted"])

    pub_client = _public_api_client(organization, workspace, user)
    resume_url = (
        f"/tracer/public/v1/projects/{observe_project.id}"
        f"/export-schedules/{schedule_id}/resume/"
    )
    resp = pub_client.post(resume_url, format="json")
    assert resp.status_code == 200, resp.data
    assert resp.data["enabled"] is True

    ExportSchedule.objects.filter(pk=schedule_id).update(
        enabled=False,
        destination=WAREHOUSE_DESTINATION,
        format="csv",
    )
    invalid_resp = pub_client.post(resume_url, format="json")
    assert invalid_resp.status_code == 400
