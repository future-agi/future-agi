"""Regression tests for scheduled export dispatch, project-delete media cleanup,
and embedding-projection cache invalidation."""

import hashlib
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.models.workspace import Workspace
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.services import embedding_projection as ep
from tracer.services.project_deletion import soft_delete_projects
from tracer.tasks import dispatch_export_schedules
from tracer.utils import trace_scanner

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

DELETE_MEDIA = "tracer.utils.media_offload.delete_media_object"
PUBLISH_INVALIDATION = "tracer.services.project_deletion.publish_project_invalidation"


def _make_schedule(project, user, *, age_hours=2, enabled=True):
    item = ExportSchedule.objects.create(
        project=project,
        created_by=user,
        row_type="traces",
        format="csv",
        filters={"filters": []},
        interval="hourly",
        destination={
            "bucket": "export-test",
            "prefix": "archive",
            "region": "us-east-1",
        },
        encrypted_credentials=b"encrypted-fixture",
        enabled=enabled,
    )
    ExportSchedule.objects.filter(pk=item.pk).update(
        created_at=timezone.now() - timedelta(hours=age_hours)
    )
    item.refresh_from_db()
    return item


def _make_media(project, payload: bytes):
    digest = hashlib.sha256(payload).hexdigest()
    key = f"observe-media/{project.organization_id}/{project.id}/{digest}.png"
    return ObserveMedia.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        sha256=digest,
        mime_type="image/png",
        size_bytes=len(payload),
        storage_key=key,
    )


def test_dispatch_export_schedules_queues_due_schedule_and_skips_deleted_project(
    project, user, django_capture_on_commit_callbacks
):
    due = _make_schedule(project, user)
    deleted_project = Project.objects.create(
        name="Deleted scheduled export project",
        organization=project.organization,
        workspace=project.workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
        deleted=True,
        deleted_at=timezone.now(),
    )
    _make_schedule(deleted_project, user)

    # Call the unwrapped activity body inside pytest-django's TestCase
    # transaction so temporal_activity's close_old_connections() wrapper does
    # not mark the outer atomic block for rollback.
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay") as enqueue:
        with django_capture_on_commit_callbacks(execute=True):
            queued = dispatch_export_schedules._original_func()

    assert len(queued) == 1
    job = BulkExportJob.objects.get(pk=queued[0])
    assert job.schedule_id == due.id
    assert job.project_id == project.id
    enqueue.assert_called_once_with(str(job.id))

    # A second tick while the job is still queued does not enqueue a duplicate.
    with patch("tracer.tasks.bulk_export.process_bulk_export.delay") as enqueue_again:
        with django_capture_on_commit_callbacks(execute=True):
            assert dispatch_export_schedules._original_func() == []
    enqueue_again.assert_not_called()


def test_soft_delete_projects_retires_media_objects_after_commit_and_disables_schedules(
    project, user, django_capture_on_commit_callbacks
):
    first = _make_media(project, b"fixture-media-one")
    second = _make_media(project, b"fixture-media-two")
    schedule = _make_schedule(project, user)

    with patch(DELETE_MEDIA) as delete_media, patch(PUBLISH_INVALIDATION):
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            soft_delete_projects(Project.objects.filter(pk=project.pk), "observe")

        # Soft-delete and schedule disable are recorded atomically, but object
        # storage removal must wait for commit.
        delete_media.assert_not_called()
        assert not ObserveMedia.no_workspace_objects.filter(project=project).exists()
        assert (
            ObserveMedia.all_objects.filter(project=project, deleted=True).count() == 2
        )
        schedule.refresh_from_db()
        assert schedule.enabled is False

        for callback in callbacks:
            callback()

    removed = sorted(call.args[0] for call in delete_media.call_args_list)
    assert removed == sorted([first.storage_key, second.storage_key])


def test_soft_delete_projects_rollback_keeps_media_objects(project):
    media = _make_media(project, b"fixture-media-rollback")

    with patch(DELETE_MEDIA) as delete_media, patch(PUBLISH_INVALIDATION):
        with pytest.raises(RuntimeError, match="rolled back"):
            with transaction.atomic():
                soft_delete_projects(Project.objects.filter(pk=project.pk), "observe")
                raise RuntimeError("rolled back")

    delete_media.assert_not_called()
    assert ObserveMedia.no_workspace_objects.filter(pk=media.pk).exists()


def test_soft_delete_projects_disables_observability_provider(
    project, organization, workspace, user
):
    other_project = Project.objects.create(
        name="Other live voice project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    other_workspace = Workspace.objects.create(
        name="Secondary workspace",
        organization=organization,
    )
    same_ws_provider = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    cross_ws_provider = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=other_workspace,
    )
    other_provider = ObservabilityProvider.no_workspace_objects.create(
        project=other_project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )

    set_workspace_context(
        workspace=project.workspace,
        organization=project.organization,
        user=user,
    )
    with patch(DELETE_MEDIA), patch(PUBLISH_INVALIDATION):
        soft_delete_projects(Project.objects.filter(pk=project.pk), "observe")

    same_ws_provider.refresh_from_db()
    cross_ws_provider.refresh_from_db()
    other_provider.refresh_from_db()
    assert same_ws_provider.enabled is False
    assert same_ws_provider.deleted is False
    assert cross_ws_provider.enabled is False
    assert cross_ws_provider.deleted is False
    assert other_provider.enabled is True


def test_embed_trace_inputs_invalidates_cached_projection_per_project(
    project, organization, workspace
):
    other_project = Project.objects.create(
        name="Other projection project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    end = timezone.now()
    start = end - timedelta(hours=1)
    rounded_start, rounded_end = ep.round_window(start, end)

    cache.set(
        ep._cache_key(str(project.id), rounded_start, rounded_end),
        {"points": [{"trace_id": "t1"}]},
        60,
    )
    cache.set(
        ep._cache_key(str(other_project.id), rounded_start, rounded_end),
        {"points": [{"trace_id": "t2"}]},
        60,
    )
    assert ep.get_cached_projection(str(project.id), start, end) is not None
    assert ep.get_cached_projection(str(other_project.id), start, end) is not None

    trace_id = str(uuid.uuid4())
    inp = SimpleNamespace(
        trace_id=trace_id,
        project_id=str(project.id),
        input_text="sample root input",
        has_issues=False,
        kevinified_text="sample root input",
    )
    with (
        patch.object(trace_scanner, "get_trace_input_data", return_value=[inp]),
        patch.object(trace_scanner, "embed_texts", return_value=[[0.1, 0.2]]),
        patch.object(trace_scanner, "store_trace_input_embeddings", return_value=1),
    ):
        stored = trace_scanner.embed_trace_inputs([trace_id], str(project.id))

    assert stored == 1
    assert ep.get_cached_projection(str(project.id), start, end) is None
    assert ep.get_cached_projection(str(other_project.id), start, end) is not None


def test_embed_trace_inputs_tolerates_projection_cache_invalidation_error():
    trace_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    inp = SimpleNamespace(
        trace_id=trace_id,
        project_id=project_id,
        input_text="sample root input",
        has_issues=False,
        kevinified_text="sample root input",
    )
    with (
        patch.object(trace_scanner, "get_trace_input_data", return_value=[inp]),
        patch.object(trace_scanner, "embed_texts", return_value=[[0.1, 0.2]]),
        patch.object(trace_scanner, "store_trace_input_embeddings", return_value=1),
        patch.object(
            ep, "invalidate_projection", side_effect=RuntimeError("redis down")
        ),
    ):
        stored = trace_scanner.embed_trace_inputs([trace_id], project_id)

    assert stored == 1
