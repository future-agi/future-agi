"""A scheduled export runs as the admin who last saved it, and its reads show
the newest run's status."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.workspace_membership import create_workspace_membership
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.services.bulk_export import read_observe_page
from tracer.services.export_schedule import (
    dispatch_due_exports,
    last_run_status,
    last_run_statuses,
)

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

SNOWFLAKE = {
    "type": "snowflake",
    "account": "acct",
    "user": "loader",
    "warehouse": "wh",
    "database": "db",
    "schema": "public",
    "table": "traces",
}


class _ReachedQuery(Exception):
    """Raised once the principal and workspace checks have passed."""


def _admin(organization, *, role=OrganizationRoles.ADMIN, level=Level.ADMIN):
    admin = User.objects.create_user(
        email=f"admin-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Admin",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=admin,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return admin


def _member_client(organization, workspace):
    """A workspace member without integration-admin rights."""
    member = _admin(organization, role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    create_workspace_membership(
        workspace=workspace,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client


def _schedule(project, creator, *, destination=None, fmt="csv"):
    item = ExportSchedule.objects.create(
        project=project,
        created_by=creator,
        row_type="traces",
        format=fmt,
        filters={"filters": []},
        interval="hourly",
        destination=destination
        or {"bucket": "export-test", "prefix": "archive", "region": "us-east-1"},
        encrypted_credentials=b"encrypted-fixture",
    )
    ExportSchedule.objects.filter(pk=item.pk).update(
        created_at=timezone.now() - timedelta(hours=2)
    )
    item.refresh_from_db()
    return item


def _job(schedule, status, *, created_by=None, **extra):
    return BulkExportJob.objects.create(
        project=schedule.project,
        created_by=created_by or schedule.created_by,
        schedule=schedule,
        row_type=schedule.row_type,
        filters=schedule.filters,
        format=schedule.format,
        destination=extra.pop("destination", schedule.destination),
        status=status,
        **extra,
    )


def _patch(client, schedule, body):
    return client.patch(f"/tracer/export-schedules/{schedule.id}/", body, format="json")


def _changed_fields(schedule):
    row = (
        AuditLog.objects.filter(
            target_id=schedule.id, action=AuditAction.EXPORT_SCHEDULE_CHANGED
        )
        .order_by("-created_at")
        .first()
    )
    return row.metadata["changed_fields"]


def _dispatch(django_capture_on_commit_callbacks):
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay"):
        with django_capture_on_commit_callbacks(execute=True):
            return dispatch_due_exports()


def test_patch_rebinds_principal_after_creator_deactivated(
    auth_client, user, organization, project
):
    creator = _admin(organization)
    schedule = _schedule(project, creator)
    User.objects.filter(pk=creator.pk).update(is_active=False)

    response = _patch(auth_client, schedule, {"interval": "daily"})

    assert response.status_code == 200, response.content
    schedule.refresh_from_db()
    assert schedule.created_by_id == user.id
    assert _changed_fields(schedule) == ["created_by", "interval"]


def test_empty_patch_rebinds_principal_after_creator_deactivated(
    auth_client, user, organization, project
):
    creator = _admin(organization)
    schedule = _schedule(project, creator)
    User.objects.filter(pk=creator.pk).update(is_active=False)

    response = _patch(auth_client, schedule, {})

    assert response.status_code == 200, response.content
    schedule.refresh_from_db()
    assert schedule.created_by_id == user.id
    assert _changed_fields(schedule) == ["created_by"]


def test_patch_rebinds_principal_after_creator_deleted(auth_client, user, project):
    schedule = _schedule(project, None)

    response = _patch(auth_client, schedule, {"enabled": False})

    assert response.status_code == 200, response.content
    schedule.refresh_from_db()
    assert schedule.created_by_id == user.id


def test_patch_by_member_is_refused_and_keeps_principal(
    user, organization, workspace, project
):
    schedule = _schedule(project, user)
    client = _member_client(organization, workspace)
    try:
        response = _patch(client, schedule, {"interval": "daily"})
    finally:
        client.stop_workspace_injection()

    assert response.status_code == 403, response.content
    schedule.refresh_from_db()
    assert schedule.created_by_id == user.id
    assert schedule.interval == "hourly"
    assert not AuditLog.objects.filter(target_id=schedule.id).exists()


def test_patch_by_current_principal_does_not_audit_principal_change(
    auth_client, user, project
):
    schedule = _schedule(project, user)

    response = _patch(auth_client, schedule, {"enabled": False})

    assert response.status_code == 200, response.content
    schedule.refresh_from_db()
    assert schedule.created_by_id == user.id
    assert _changed_fields(schedule) == ["enabled"]


def test_rebound_schedule_dispatches_job_as_editor(
    auth_client, user, organization, project, django_capture_on_commit_callbacks
):
    creator = _admin(organization)
    schedule = _schedule(project, creator)
    User.objects.filter(pk=creator.pk).update(is_active=False)
    assert _patch(auth_client, schedule, {"enabled": True}).status_code == 200

    queued = _dispatch(django_capture_on_commit_callbacks)

    assert len(queued) == 1
    job = BulkExportJob.objects.get(pk=queued[0])
    assert job.created_by_id == user.id
    # The principal and workspace checks pass; the query step is reached.
    with patch(
        "tracer.serializers.bulk_export.validate_export_query",
        side_effect=_ReachedQuery,
    ):
        with pytest.raises(_ReachedQuery):
            read_observe_page(job, None)


def test_failed_warehouse_window_retried_as_editor_with_same_run_key(
    auth_client, user, organization, project, django_capture_on_commit_callbacks
):
    creator = _admin(organization)
    schedule = _schedule(project, creator, destination=SNOWFLAKE, fmt="parquet")
    window_end = schedule.created_at + timedelta(hours=1)
    failed = _job(
        schedule,
        "failed",
        destination={**SNOWFLAKE, "run_key": "run-key-1"},
        window_end=window_end,
        error="Export principal is no longer available",
    )
    User.objects.filter(pk=creator.pk).update(is_active=False)
    assert _patch(auth_client, schedule, {"enabled": True}).status_code == 200

    queued = _dispatch(django_capture_on_commit_callbacks)

    assert len(queued) == 1
    retry = BulkExportJob.objects.get(pk=queued[0])
    assert retry.pk != failed.pk
    assert retry.created_by_id == user.id
    assert retry.window_end == window_end
    assert retry.destination["run_key"] == "run-key-1"


def test_last_run_statuses_newest_job_wins(user, project):
    schedule = _schedule(project, user)
    idle = _schedule(project, user)
    older = _job(schedule, "completed")
    BulkExportJob.objects.filter(pk=older.pk).update(
        created_at=timezone.now() - timedelta(minutes=5)
    )
    _job(schedule, "failed")

    assert last_run_statuses([schedule.id, idle.id]) == {schedule.id: "failed"}
    assert last_run_status(schedule.id) == "failed"
    assert last_run_status(idle.id) is None


def test_schedule_reads_expose_last_status(
    auth_client, user, project, django_assert_max_num_queries
):
    failing = _schedule(project, user)
    _job(failing, "failed")
    idle = _schedule(project, user)

    listed = auth_client.get(
        "/tracer/export-schedules/", {"project_id": str(project.id)}
    )
    detail = auth_client.get(f"/tracer/export-schedules/{failing.id}/")

    assert listed.status_code == 200, listed.content
    by_id = {item["id"]: item for item in listed.json()["results"]}
    assert by_id[str(failing.id)]["last_status"] == "failed"
    assert by_id[str(idle.id)]["last_status"] is None
    assert detail.json()["last_status"] == "failed"
    # Statuses are read in one query, however many schedules the list has.
    for _ in range(3):
        _schedule(project, user)
    with django_assert_max_num_queries(30) as captured:
        auth_client.get("/tracer/export-schedules/", {"project_id": str(project.id)})
    status_queries = [
        query
        for query in captured.captured_queries
        if BulkExportJob._meta.db_table in query["sql"]
    ]
    assert len(status_queries) == 1


def test_public_schedule_reads_keep_last_status(user, organization, workspace, project):
    schedule = _schedule(project, user)
    _job(schedule, "failed")
    raw_secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"pq_{uuid.uuid4().hex}",
        secret_key=raw_secret,
        name="schedule-reads",
        enabled=True,
        type="user",
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=raw_secret)
    base = f"/tracer/public/v1/projects/{project.id}/export-schedules/"

    listed = client.get(base)
    paused = client.post(f"{base}{schedule.id}/pause/", {}, format="json")

    assert listed.status_code == 200, listed.content
    assert listed.json()["results"][0]["last_status"] == "failed"
    assert paused.status_code == 200, paused.content
    assert paused.json()["last_status"] == "failed"
