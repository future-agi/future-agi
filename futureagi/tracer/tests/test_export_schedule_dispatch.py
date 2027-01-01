"""Scheduled exports from the saved form to the exported file.

The periodic job queues the window of every schedule whose hour or day has
passed, a few at a time. A schedule that cannot run says why in the list and
never stops the ones after it.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.workspace_membership import create_workspace_membership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.models.project import Project
from tracer.services import export_schedule
from tracer.services.bulk_export import (
    EXPORT_TIMED_OUT_MESSAGE,
    ExportPage,
    read_observe_page,
    run_export,
)
from tracer.services.export_destination import ExportConfigurationError
from tracer.services.export_schedule import (
    INVALID_SCHEDULE_MESSAGE,
    RETRY_DELAY,
    SETTLE_DELAY,
    dispatch_due_exports,
)
from tracer.tasks.export_schedule import dispatch_export_schedules
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)

pytestmark = pytest.mark.django_db

ENQUEUE = "tracer.tasks.bulk_export.process_bulk_export.delay"
SCHEDULES = "/tracer/export-schedules/"
HOUR = timedelta(hours=1)


def _schedule(project, user, *, age=2 * HOUR, **changes):
    item = ExportSchedule.objects.create(
        **{
            "project": project,
            "created_by": user,
            "row_type": "traces",
            "filters": {"filters": []},
            "interval": "hourly",
            "destination": {
                "bucket": "exports",
                "prefix": "",
                "region": "eu-west-1",
            },
            "encrypted_credentials": b"encrypted",
            **changes,
        }
    )
    ExportSchedule.objects.filter(pk=item.pk).update(created_at=timezone.now() - age)
    item.refresh_from_db()
    return item


def _listed(client, project):
    response = client.get(SCHEDULES, {"project_id": str(project.id)})
    assert response.status_code == 200, response.content
    return {row["id"]: row for row in response.json()["results"]}


def test_a_saved_schedule_is_exported_when_its_hour_has_passed(
    auth_client, observe_project, user, django_capture_on_commit_callbacks
):
    # The request of BulkExportScheduleDialog.jsx.
    response = auth_client.post(
        SCHEDULES,
        {
            "project_id": str(observe_project.id),
            "row_type": "traces",
            "filters": {"filters": [], "attribute_keys": []},
            "format": "csv",
            "fields": [],
            "compression": "none",
            "interval": "hourly",
            "destination": {
                "bucket": "their-exports",
                "region": "eu-west-1",
                "prefix": "observe/",
            },
            "credentials": {
                "aws_access_key_id": "key-id",
                "aws_secret_access_key": "key-value",
            },
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    created = response.json()
    assert (created["last_status"], created["last_error"]) == (None, None)
    schedule = ExportSchedule.objects.get(pk=created["id"])
    due_at = schedule.created_at + HOUR + SETTLE_DELAY
    assert parse_datetime(created["next_run_at"]) == due_at

    with patch(ENQUEUE) as enqueue:
        with django_capture_on_commit_callbacks(execute=True):
            assert dispatch_due_exports(now=due_at - timedelta(seconds=1)) == []
            [job_id] = dispatch_due_exports(now=due_at)
        # The job is still queued on the next tick, by the test's clock.
        BulkExportJob.objects.filter(pk=job_id).update(created_at=due_at)
        with django_capture_on_commit_callbacks(execute=True):
            assert dispatch_due_exports(now=due_at + timedelta(minutes=1)) == []
    enqueue.assert_called_once_with(job_id)
    assert _listed(auth_client, observe_project)[created["id"]]["last_status"] == (
        "queued"
    )

    job = BulkExportJob.objects.get(pk=job_id)
    [window] = [
        item["filter_config"]["filter_value"]
        for item in job.filters["filters"]
        if item["column_id"] == "created_at"
    ]
    assert [parse_datetime(bound) for bound in window] == [
        schedule.created_at,
        schedule.created_at + HOUR,
    ]

    with patch("tracer.services.export_destination.S3ExportDestination") as bucket:
        page = ExportPage(rows=[{"trace_id": "t-1"}], fields=["trace_id"])
        run_export(job_id, read_page=lambda *_args: page)

    assert bucket.call_args.kwargs["bucket"] == "their-exports"
    assert bucket.call_args.kwargs["credentials"] == {
        "aws_access_key_id": "key-id",
        "aws_secret_access_key": "key-value",
    }
    bucket.return_value.write.assert_called_once()
    row = _listed(auth_client, observe_project)[created["id"]]
    assert (row["last_status"], row["last_error"]) == ("completed", None)
    assert parse_datetime(row["last_run_at"]) == schedule.created_at + HOUR
    assert parse_datetime(row["next_run_at"]) == due_at + HOUR


def test_the_periodic_job_queues_only_live_and_enabled_schedules(
    observe_project, user, django_capture_on_commit_callbacks
):
    due = _schedule(observe_project, user)
    _schedule(observe_project, user, enabled=False)
    _schedule(observe_project, user, age=HOUR)
    _schedule(observe_project, user, interval="daily")
    deleted = Project.objects.create(
        name="Deleted project",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
        deleted=True,
        deleted_at=timezone.now(),
    )
    _schedule(deleted, user)

    # The body of the activity: its wrapper closes the test's connection.
    with (
        patch(ENQUEUE) as enqueue,
        django_capture_on_commit_callbacks(execute=True),
    ):
        [job_id] = dispatch_export_schedules._original_func()

    enqueue.assert_called_once_with(job_id)
    assert BulkExportJob.objects.get().schedule_id == due.id


def test_a_schedule_that_cannot_run_says_why_and_stops_no_other(
    auth_client, observe_project, user
):
    broken = [
        _schedule(observe_project, user, filters={"filters": "traces"}),
        _schedule(
            observe_project,
            user,
            filters={"filters": [], "relative_window": {"lookback_seconds": 0}},
        ),
    ]
    healthy = _schedule(observe_project, user)
    now = timezone.now()

    [job_id] = dispatch_due_exports(now=now)

    assert BulkExportJob.objects.get(pk=job_id).schedule_id == healthy.id
    rows = _listed(auth_client, observe_project)
    for schedule in broken:
        row = rows[str(schedule.id)]
        assert row["last_status"] == "failed"
        assert row["last_error"] == INVALID_SCHEDULE_MESSAGE
        assert row["last_run_at"] is None
    assert rows[str(healthy.id)]["last_error"] is None

    # It is checked again later, not on every tick.
    dispatch_due_exports(now=now + timedelta(minutes=1))
    attempts = BulkExportJob.objects.filter(schedule__in=broken)
    assert attempts.count() == 2
    dispatch_due_exports(now=now + RETRY_DELAY + timedelta(minutes=1))
    assert attempts.count() == 4


def test_an_unexpected_error_in_one_schedule_stops_no_other(
    observe_project, user, monkeypatch
):
    first = _schedule(observe_project, user)
    second = _schedule(observe_project, user)
    window = export_schedule._new_window

    def fail_first(schedule, *args):
        if schedule.pk == first.pk:
            raise RuntimeError("unexpected")
        return window(schedule, *args)

    monkeypatch.setattr(export_schedule, "_new_window", fail_first)

    [job_id] = dispatch_due_exports()

    assert BulkExportJob.objects.get(pk=job_id).schedule_id == second.id


def test_an_export_whose_author_left_says_so(observe_project, user):
    schedule = _schedule(observe_project, user)
    [job_id] = dispatch_due_exports()
    BulkExportJob.objects.filter(pk=job_id).update(created_by=None)
    job = BulkExportJob.objects.get(pk=job_id)
    with pytest.raises(ExportConfigurationError, match="no longer has access"):
        read_observe_page(job, None)

    run_export(job_id, destination=MagicMock())

    job.refresh_from_db()
    assert job.status == "failed"
    assert "no longer has access" in job.error
    schedule.refresh_from_db()
    assert schedule.last_run_at is None


def test_an_export_whose_author_lost_the_workspace_says_so(
    auth_client, observe_project, workspace
):
    """The author stays in the organization, so only the workspace is gone."""
    organization = observe_project.organization
    author = User.objects.create_user(
        email=f"export-author-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=author,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    create_workspace_membership(
        workspace=workspace,
        user=author,
        role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
        level=Level.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )
    schedule = _schedule(observe_project, author)
    [job_id] = dispatch_due_exports()
    assert author.can_access_workspace(workspace)
    WorkspaceMembership.no_workspace_objects.filter(user=author).update(is_active=False)
    assert author.can_access_organization(organization)

    run_export(job_id, destination=MagicMock())

    row = _listed(auth_client, observe_project)[str(schedule.id)]
    assert row["last_status"] == "failed"
    assert row["last_error"] == (
        "Export workspace is no longer available to the person who created this "
        "export. Create it again."
    )
    assert row["last_run_at"] is None


def _queued_schedules(now):
    """The schedules whose window a tick at ``now`` queued."""
    jobs = BulkExportJob.objects.filter(pk__in=dispatch_due_exports(now=now))
    return set(jobs.values_list("schedule_id", flat=True))


def test_one_organization_runs_only_a_few_windows_at_once(
    observe_project, user, monkeypatch
):
    monkeypatch.setattr(export_schedule, "MAX_ORG_ACTIVE_WINDOWS", 2)
    first, second, third, fourth = [
        _schedule(observe_project, user, age=age * HOUR) for age in (5, 4, 3, 2)
    ]
    _org, _workspace, other_user, other_project = _make_tenant("export-places")
    other = _schedule(other_project, other_user)
    now = timezone.now()

    # The longest waiting first, and another organization has its own places.
    assert _queued_schedules(now) == {first.id, second.id, other.id}
    assert _queued_schedules(now + timedelta(minutes=1)) == set()

    # A finished window frees its place.
    BulkExportJob.objects.filter(schedule=first).update(status="completed")
    assert _queued_schedules(now + timedelta(minutes=2)) == {third.id}

    # So does one whose worker died.
    BulkExportJob.objects.filter(schedule=second).update(
        status="running", started_at=now - 2 * HOUR
    )
    assert _queued_schedules(now + timedelta(minutes=3)) == {fourth.id}


def test_all_organizations_together_have_a_limit_too(
    observe_project, user, monkeypatch
):
    monkeypatch.setattr(export_schedule, "MAX_ACTIVE_WINDOWS", 1)
    _org, _workspace, other_user, other_project = _make_tenant("export-places")
    newer = _schedule(other_project, other_user, age=2 * HOUR)
    older = _schedule(observe_project, user, age=3 * HOUR)
    now = timezone.now()

    assert _queued_schedules(now) == {older.id}

    BulkExportJob.objects.filter(schedule=older).update(status="completed")
    assert _queued_schedules(now + timedelta(minutes=1)) == {newer.id}


def test_a_schedule_that_keeps_timing_out_takes_turns(
    observe_project, user, monkeypatch
):
    """Its parts are read without a wait, so it could hold the place for good."""
    monkeypatch.setattr(export_schedule, "MAX_ORG_ACTIVE_WINDOWS", 1)
    heavy = _schedule(observe_project, user, age=5 * HOUR)
    light = _schedule(observe_project, user)
    now = timezone.now()
    assert _queued_schedules(now) == {heavy.id}
    BulkExportJob.objects.filter(schedule=heavy).update(
        status="failed",
        error=EXPORT_TIMED_OUT_MESSAGE,
        started_at=now,
        finished_at=now,
    )

    assert _queued_schedules(now + timedelta(minutes=1)) == {light.id}


def test_a_schedule_with_stale_settings_can_be_switched_off_but_not_on(
    auth_client, observe_project, user
):
    # A stored window the query no longer takes. Stored columns are not checked
    # again (test_export_schedule_stale_fields.py): a removed one exports empty.
    schedule = _schedule(
        observe_project,
        user,
        fields=["removed-column"],
        filters={"filters": [], "relative_window": {"lookback_seconds": 0}},
    )
    path = f"{SCHEDULES}{schedule.id}/"

    response = auth_client.patch(path, {"enabled": False}, format="json")

    assert response.status_code == 200, response.content
    assert response.json()["enabled"] is False
    assert response.json()["next_run_at"] is None
    schedule.refresh_from_db()
    assert schedule.enabled is False
    assert dispatch_due_exports() == []
    [audit] = AuditLog.objects.filter(
        action=AuditAction.EXPORT_SCHEDULE_CHANGED, target_id=schedule.id
    )
    assert audit.metadata["changed_fields"] == ["enabled"]

    response = auth_client.patch(path, {"enabled": True}, format="json")
    assert response.status_code == 400, response.content
    assert "relative_window" in response.content.decode()
    schedule.refresh_from_db()
    assert schedule.enabled is False


def test_switching_a_failed_schedule_off_and_on_tries_it_without_the_wait(
    auth_client, observe_project, user
):
    """What the list tells the reader to do (BulkExportSchedulesDialog.jsx)."""
    schedule = _schedule(observe_project, user)
    now = timezone.now()
    [job_id] = dispatch_due_exports(now=now)
    BulkExportJob.objects.filter(pk=job_id).update(
        status="failed", error="Failed", started_at=now, finished_at=now
    )
    soon = now + timedelta(minutes=1)
    assert _queued_schedules(soon) == set()

    for enabled in (False, True):
        response = auth_client.patch(
            f"{SCHEDULES}{schedule.id}/", {"enabled": enabled}, format="json"
        )
        assert response.status_code == 200, response.content
        assert response.json()["last_status"] == "failed"

    assert _queued_schedules(soon) == {schedule.id}


def test_the_public_api_gives_the_same_next_run():
    org, ws, user, project = _make_tenant("export-next")
    schedule = _schedule(project, user)
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))

    response = client.get(f"/tracer/public/v1/projects/{project.id}/export-schedules/")

    assert response.status_code == 200, response.content
    [row] = response.json()["results"]
    assert parse_datetime(row["next_run_at"]) == (
        schedule.created_at + HOUR + SETTLE_DELAY
    )
