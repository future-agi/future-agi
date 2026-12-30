"""Retry and Cancel for the caller's own one-off exports."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import MagicMock, patch

import pytest
from django.db import close_old_connections
from django.utils import timezone

from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _jwt_client,
    _make_workspace_user,
    _member_client,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.services.bulk_export import (
    EXPORT_CANCELLED_MESSAGE,
    EXPORT_CAP_MESSAGE,
    JOB_TIMEOUT_SECONDS,
    QUEUED_JOB_TIMEOUT_SECONDS,
    ExportPage,
    fail_export,
    run_export,
)
from tracer.services.bulk_export_topic import TopicFilterUnavailable
from tracer.services.export_destination import PRIVATE_EXPORT_PREFIX
from tracer.tests.test_observe_api_gaps import _make_tenant

pytestmark = pytest.mark.django_db

DELAY = "tracer.views.bulk_export.process_bulk_export.delay"
OPTIONS = {
    "row_type": "traces",
    "filters": {"filters": [], "attribute_keys": []},
    "format": "parquet",
    "fields": ["created_at", "node_type"],
    "compression": "gzip",
}
# The state each action accepts.
ACTIONS = [("retry", "failed"), ("cancel", "queued")]


def _job(project, user, state, **extra):
    return BulkExportJob.objects.create(
        project=project, created_by=user, status=state, **{**OPTIONS, **extra}
    )


def _url(job, action):
    return f"/tracer/bulk-exports/{job.id}/{action}/"


def _post(client, job, action, capture):
    with patch(DELAY) as delay, capture(execute=True):
        response = client.post(_url(job, action), {}, format="json")
    return response, delay


def _age(job, **delta):
    BulkExportJob.objects.filter(pk=job.pk).update(
        created_at=timezone.now() - timedelta(**delta)
    )


def _viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="export-viewer",
    )


def test_retry_queues_a_new_job_with_the_same_options(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    job = _job(observe_project, user, "failed", error="Export failed.", row_count=7)

    response, delay = _post(
        auth_client, job, "retry", django_capture_on_commit_callbacks
    )

    assert response.status_code == 202, response.content
    body = response.json()
    assert body["id"] != str(job.id)
    assert (body["status"], body["error"], body["row_count"]) == ("queued", "", 0)
    retried = BulkExportJob.objects.get(pk=body["id"])
    assert {name: getattr(retried, name) for name in OPTIONS} == OPTIONS
    assert (retried.project_id, retried.created_by_id) == (
        observe_project.id,
        user.id,
    )
    assert (retried.schedule_id, retried.destination) == (None, {})
    delay.assert_called_once_with(str(retried.id))
    job.refresh_from_db()
    assert (job.status, job.error, job.row_count) == ("failed", "Export failed.", 7)


@pytest.mark.parametrize("state", ["queued", "running"])
def test_cancel_ends_an_active_job_and_it_can_be_retried(
    auth_client, user, observe_project, state, django_capture_on_commit_callbacks
):
    job = _job(observe_project, user, state)

    response, _ = _post(auth_client, job, "cancel", django_capture_on_commit_callbacks)

    assert response.status_code == 200, response.content
    body = response.json()
    assert (body["id"], body["status"]) == (str(job.id), "failed")
    assert body["error"] == EXPORT_CANCELLED_MESSAGE
    assert body["download_url"] is None
    job.refresh_from_db()
    assert (job.status, job.error) == ("failed", EXPORT_CANCELLED_MESSAGE)
    assert job.finished_at is not None

    response, delay = _post(
        auth_client, job, "retry", django_capture_on_commit_callbacks
    )

    assert response.status_code == 202, response.content
    delay.assert_called_once_with(response.json()["id"])


@pytest.mark.parametrize(
    ("action", "state", "code"),
    [
        ("retry", "queued", "export_not_retryable"),
        ("retry", "running", "export_not_retryable"),
        ("retry", "completed", "export_not_retryable"),
        ("cancel", "completed", "export_not_cancellable"),
        ("cancel", "failed", "export_not_cancellable"),
    ],
)
def test_an_action_in_the_wrong_state_is_a_conflict(
    auth_client,
    user,
    observe_project,
    action,
    state,
    code,
    django_capture_on_commit_callbacks,
):
    job = _job(observe_project, user, state, error="kept")

    response, delay = _post(
        auth_client, job, action, django_capture_on_commit_callbacks
    )

    assert response.status_code == 409, response.content
    assert response.json()["code"] == code
    job.refresh_from_db()
    assert (job.status, job.error) == (state, "kept")
    assert BulkExportJob.objects.count() == 1
    delay.assert_not_called()


@pytest.mark.parametrize(("action", "state"), ACTIONS)
def test_another_member_of_the_workspace_gets_404(
    user,
    organization,
    workspace,
    observe_project,
    action,
    state,
    django_capture_on_commit_callbacks,
):
    job = _job(observe_project, user, state)

    response, delay = _post(
        _member_client(organization, workspace),
        job,
        action,
        django_capture_on_commit_callbacks,
    )

    assert response.status_code == 404, response.content
    job.refresh_from_db()
    assert job.status == state
    assert BulkExportJob.objects.count() == 1
    delay.assert_not_called()


@pytest.mark.parametrize("scope", ["organization", "workspace"])
@pytest.mark.parametrize(("action", "state"), ACTIONS)
def test_a_job_outside_the_callers_scope_is_404(
    user,
    organization,
    observe_project,
    action,
    state,
    scope,
    django_capture_on_commit_callbacks,
):
    if scope == "organization":
        other_org, other_workspace, _, _ = _make_tenant("export-scope")
    else:
        other_org = organization
        other_workspace = Workspace.no_workspace_objects.create(
            name=f"Other {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            created_by=user,
        )
    outsider = _viewer(other_org, other_workspace)
    # The caller's own job, so only the project's scope can hide it.
    job = _job(observe_project, outsider, state)

    response, delay = _post(
        _jwt_client(outsider, other_org, other_workspace),
        job,
        action,
        django_capture_on_commit_callbacks,
    )

    assert response.status_code == 404, response.content
    job.refresh_from_db()
    assert job.status == state
    assert BulkExportJob.objects.count() == 1
    delay.assert_not_called()


@pytest.mark.parametrize("kind", ["scheduled", "destination"])
@pytest.mark.parametrize(("action", "state"), ACTIONS)
def test_scheduled_and_customer_destination_jobs_are_404(
    auth_client,
    user,
    observe_project,
    action,
    state,
    kind,
    django_capture_on_commit_callbacks,
):
    if kind == "scheduled":
        extra = {
            "schedule": ExportSchedule.objects.create(
                project=observe_project,
                created_by=user,
                row_type="traces",
                format="csv",
                interval="daily",
                encrypted_credentials=b"enc",
            )
        }
    else:
        extra = {"destination": {"type": "s3", "bucket": "customer-bucket"}}
    job = _job(observe_project, user, state, **extra)

    response, delay = _post(
        auth_client, job, action, django_capture_on_commit_callbacks
    )

    assert response.status_code == 404, response.content
    job.refresh_from_db()
    assert job.status == state
    assert BulkExportJob.objects.count() == 1
    delay.assert_not_called()


def test_a_workspace_viewer_cancels_and_retries_their_own_export(
    organization, workspace, observe_project, django_capture_on_commit_callbacks
):
    viewer = _viewer(organization, workspace)
    client = _jwt_client(viewer, organization, workspace)
    job = _job(observe_project, viewer, "queued")

    cancelled, _ = _post(client, job, "cancel", django_capture_on_commit_callbacks)
    retried, delay = _post(client, job, "retry", django_capture_on_commit_callbacks)

    assert cancelled.status_code == 200, cancelled.content
    assert retried.status_code == 202, retried.content
    delay.assert_called_once_with(retried.json()["id"])


def test_retry_counts_against_the_export_cap(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    for state in ("queued", "queued", "running"):
        _job(observe_project, user, state, format="csv")
    job = _job(observe_project, user, "failed")

    response, delay = _post(
        auth_client, job, "retry", django_capture_on_commit_callbacks
    )

    assert response.status_code == 429, response.content
    assert response.json()["code"] == "export_limit"
    assert response.json()["message"] == EXPORT_CAP_MESSAGE
    assert BulkExportJob.objects.count() == 4
    delay.assert_not_called()


def test_a_second_retry_waits_for_the_first(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    job = _job(observe_project, user, "failed")
    first, _ = _post(auth_client, job, "retry", django_capture_on_commit_callbacks)
    assert first.status_code == 202, first.content

    second, delay = _post(auth_client, job, "retry", django_capture_on_commit_callbacks)

    assert second.status_code == 409, second.content
    assert second.json()["code"] == "export_in_progress"
    assert BulkExportJob.objects.count() == 2
    delay.assert_not_called()

    fail_export(first.json()["id"])
    third, _ = _post(auth_client, job, "retry", django_capture_on_commit_callbacks)
    assert third.status_code == 202, third.content


def test_a_lost_worker_does_not_hold_back_a_retry(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    lost = _job(
        observe_project,
        user,
        "running",
        started_at=timezone.now() - timedelta(seconds=JOB_TIMEOUT_SECONDS + 600),
    )
    _age(lost, seconds=JOB_TIMEOUT_SECONDS + 600)
    job = _job(observe_project, user, "failed")

    response, _ = _post(auth_client, job, "retry", django_capture_on_commit_callbacks)

    assert response.status_code == 202, response.content
    lost.refresh_from_db()
    assert lost.status == "failed"


def test_an_export_that_expired_in_the_queue_can_be_retried(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    job = _job(observe_project, user, "queued")
    _age(job, seconds=QUEUED_JOB_TIMEOUT_SECONDS + 60)

    response, delay = _post(
        auth_client, job, "retry", django_capture_on_commit_callbacks
    )

    assert response.status_code == 202, response.content
    delay.assert_called_once_with(response.json()["id"])
    job.refresh_from_db()
    assert job.status == "failed"


def test_retry_checks_the_saved_options_again(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    job = _job(observe_project, user, "failed", fields=["removed-column"])

    response, delay = _post(
        auth_client, job, "retry", django_capture_on_commit_callbacks
    )

    assert response.status_code == 400, response.content
    assert "removed-column" in response.content.decode()
    assert BulkExportJob.objects.count() == 1
    delay.assert_not_called()


def test_retry_refuses_a_topic_that_is_no_longer_available(
    auth_client, user, observe_project, django_capture_on_commit_callbacks
):
    filters = {**OPTIONS["filters"], "topic": f"intent:{uuid.uuid4()}"}
    job = _job(observe_project, user, "failed", filters=filters)

    with patch(
        "tracer.services.bulk_export_topic.resolve_topic_filter",
        side_effect=TopicFilterUnavailable("Topic is unknown or malformed."),
    ):
        response, delay = _post(
            auth_client, job, "retry", django_capture_on_commit_callbacks
        )

    assert response.status_code == 400, response.content
    assert "This topic is not available for export." in response.content.decode()
    assert BulkExportJob.objects.count() == 1
    delay.assert_not_called()


def test_a_cancelled_queued_job_is_not_run(auth_client, user, observe_project):
    job = _job(observe_project, user, "queued")
    assert auth_client.post(_url(job, "cancel")).status_code == 200
    destination, read_page = MagicMock(), MagicMock()

    run_export(str(job.id), destination=destination, read_page=read_page)

    read_page.assert_not_called()
    destination.write.assert_not_called()
    job.refresh_from_db()
    assert (job.status, job.error) == ("failed", EXPORT_CANCELLED_MESSAGE)


def test_a_worker_stops_reading_when_its_job_is_cancelled(
    auth_client, user, observe_project, mailoutbox
):
    job = _job(observe_project, user, "queued")
    destination = MagicMock()

    def cancel_during_the_first_page(_job, _cursor):
        assert auth_client.post(_url(job, "cancel")).status_code == 200
        return ExportPage(rows=[{"trace_id": "t-1"}], next_cursor="next", has_more=True)

    read_page = MagicMock(side_effect=cancel_during_the_first_page)
    run_export(str(job.id), destination=destination, read_page=read_page)

    read_page.assert_called_once()
    destination.write.assert_not_called()
    job.refresh_from_db()
    assert (job.status, job.error) == ("failed", EXPORT_CANCELLED_MESSAGE)
    assert mailoutbox == []


def test_a_job_cancelled_while_its_file_is_written_uploads_nothing(
    auth_client, user, observe_project, mailoutbox
):
    job = _job(observe_project, user, "queued")
    destination = MagicMock()

    def cancel(*_args):
        assert auth_client.post(_url(job, "cancel")).status_code == 200

    with patch("tracer.services.bulk_export._write_file", side_effect=cancel):
        run_export(
            str(job.id),
            destination=destination,
            read_page=lambda *_args: ExportPage(rows=[{"trace_id": "t-1"}]),
        )

    destination.write.assert_not_called()
    job.refresh_from_db()
    assert (job.status, job.error) == ("failed", EXPORT_CANCELLED_MESSAGE)
    assert mailoutbox == []


@pytest.fixture
def export_storage(settings):
    """The private export storage with a fake client; ``stored`` is its files."""
    settings.STORAGE_BACKEND = "minio"
    settings.UPLOAD_BUCKET_NAME = "retry-cancel"
    client = MagicMock(stored=set())
    client.bucket_exists.return_value = False

    def put_object(**upload):
        client.stored.add((upload["bucket_name"], upload["object_name"]))

    def remove_object(bucket, name):
        client.stored.remove((bucket, name))

    client.put_object.side_effect = put_object
    client.remove_object.side_effect = remove_object
    with patch("tfc.utils.storage_client.get_storage_client", return_value=client):
        yield client


def _stored_file(job):
    project = job.project
    return (
        "retry-cancel-private-exports",
        f"{PRIVATE_EXPORT_PREFIX}{project.organization_id}/{project.id}/{job.id}.csv",
    )


def _run_one_row(job):
    run_export(
        str(job.id),
        read_page=lambda *_args: ExportPage(rows=[{"trace_id": "t-1"}]),
    )


@pytest.mark.parametrize("removal_error", [None, RuntimeError("bucket detail")])
@pytest.mark.parametrize("moment", ["before_the_upload", "after_the_upload"])
def test_a_job_cancelled_during_its_upload_keeps_no_file(
    auth_client,
    user,
    observe_project,
    mailoutbox,
    export_storage,
    moment,
    removal_error,
):
    job = _job(observe_project, user, "queued", format="csv", compression="none")
    store = export_storage.put_object.side_effect

    # Both moments come after the worker's last status check before the upload.
    def cancel_around_the_upload(**upload):
        if moment == "after_the_upload":
            store(**upload)
        assert auth_client.post(_url(job, "cancel")).status_code == 200
        if moment == "before_the_upload":
            store(**upload)

    export_storage.put_object.side_effect = cancel_around_the_upload
    if removal_error:
        export_storage.remove_object.side_effect = removal_error

    with patch("tracer.services.bulk_export.logger") as logger:
        _run_one_row(job)

    export_storage.put_object.assert_called_once()
    export_storage.remove_object.assert_called_once_with(*_stored_file(job))
    if removal_error:
        logger.warning.assert_called_once_with(
            "bulk_export_unused_upload_not_removed",
            job_id=str(job.id),
            error_class="RuntimeError",
        )
    else:
        assert export_storage.stored == set()
        logger.warning.assert_not_called()
    job.refresh_from_db()
    assert (job.status, job.error, job.file_location) == (
        "failed",
        EXPORT_CANCELLED_MESSAGE,
        "",
    )
    assert mailoutbox == []


def test_a_completed_export_keeps_its_file(user, observe_project, export_storage):
    job = _job(observe_project, user, "queued", format="csv", compression="none")

    _run_one_row(job)

    export_storage.remove_object.assert_not_called()
    assert export_storage.stored == {_stored_file(job)}
    job.refresh_from_db()
    assert (job.status, job.file_location) == ("completed", _stored_file(job)[1])


def test_nothing_is_removed_from_a_customer_destination(
    user, observe_project, export_storage
):
    job = _job(
        observe_project,
        user,
        "queued",
        destination={"type": "s3", "bucket": "customer-bucket"},
    )
    destination = MagicMock()
    destination.write.side_effect = lambda *_args: fail_export(job.id)

    run_export(
        str(job.id),
        destination=destination,
        read_page=lambda *_args: ExportPage(rows=[{"trace_id": "t-1"}]),
    )

    destination.write.assert_called_once()
    assert [call[0] for call in destination.method_calls] == ["write"]
    export_storage.remove_object.assert_not_called()
    job.refresh_from_db()
    assert (job.status, job.file_location) == ("failed", "")


def test_a_job_that_completes_first_is_not_cancelled(
    auth_client, user, observe_project
):
    job = _job(observe_project, user, "running")

    def complete_then_fail(job_id, message):
        BulkExportJob.objects.filter(pk=job_id).update(status="completed")
        return fail_export(job_id, message)

    with patch("tracer.views.bulk_export.fail_export", side_effect=complete_then_fail):
        response = auth_client.post(_url(job, "cancel"))

    assert response.status_code == 409, response.content
    job.refresh_from_db()
    assert (job.status, job.error) == ("completed", "")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("action", "state", "expected", "jobs"),
    [("retry", "failed", [202, 409], 2), ("cancel", "running", [200, 409], 1)],
)
def test_concurrent_requests_take_effect_once(
    auth_client, user, workspace, observe_project, action, state, expected, jobs
):
    job = _job(observe_project, user, state)
    # Finish lazy URL imports before the threads start.
    assert auth_client.get(f"/tracer/bulk-exports/{job.id}/").status_code == 200
    barrier = Barrier(2)

    def send(_index):
        close_old_connections()
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        try:
            barrier.wait(timeout=10)
            return client.post(_url(job, action), {}, format="json").status_code
        finally:
            close_old_connections()

    with patch(DELAY) as delay, ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, range(2)))

    assert sorted(results) == expected
    assert BulkExportJob.objects.filter(project=observe_project).count() == jobs
    assert delay.call_count == jobs - 1
