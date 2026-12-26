"""The background export serves what the synchronous download serves, no more.

Both paths build their rows with ``build_queue_export_rows``: source reads and
eval metrics scoped to the requester's organization and workspace, span, trace
and call content through the recording gates, and no file at all where no
recording verdict was reached. The worker has no request, so it takes that
scope from the job.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest
from django.test.utils import override_settings
from rest_framework import status
from rest_framework.utils.encoders import JSONEncoder

from model_hub.models.annotation_queues import AnnotationExportJob
from model_hub.models.choices import AnnotationExportJobStatus
from model_hub.tasks.annotation_export import (
    export_annotation_queue_async,
    render_export,
)
from model_hub.tests.test_annotation_export_batch_cap import (
    EXPORT_URL,
    _build_dataset_queue,
    _unwrap,
)
from model_hub.utils.annotation_queue_helpers import (
    CollectorSourceCache,
    SourceRecordingGate,
    SourceRecordingsUnavailable,
)
from model_hub.views.annotation_queues import (
    QUEUE_EXPORT_RETRY_MESSAGE,
    QueueExportUnavailable,
)

WITHHELD = "[withheld by recording rules]"


class _WithholdingGate(SourceRecordingGate):
    """A gate whose rules withhold every item's quoted text and scores."""

    def served_text(self, item, values):
        return WITHHELD

    def served_scores(self, item, scores):
        return []


def _make_job(queue, organization, workspace, user, export_format="json"):
    return AnnotationExportJob.objects.create(
        queue=queue,
        organization=organization,
        workspace=workspace,
        created_by=user,
        export_format=export_format,
    )


def _render_rows(job):
    fileobj, _count, _size = render_export(job)
    try:
        return json.loads(fileobj.read().decode("utf-8"))
    finally:
        fileobj.close()


@pytest.mark.django_db(transaction=True)
@override_settings(ANNOTATION_EXPORT_SYNC_MAX=50)
def test_worker_scopes_source_reads_like_the_download(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    job = _make_job(seed["queue"], organization, workspace, user)
    original = CollectorSourceCache.for_items

    with mock.patch.object(
        CollectorSourceCache,
        "for_items",
        side_effect=lambda items, **kwargs: original(items, **kwargs),
    ) as for_items:
        response = auth_client.get(
            EXPORT_URL.format(queue_id=seed["queue"].id) + "?export_format=json"
        )
        assert response.status_code == status.HTTP_200_OK
        _render_rows(job)

    assert for_items.call_count == 2
    for call in for_items.call_args_list:
        assert call.kwargs["organization"].pk == organization.pk
        assert call.kwargs["workspace"].pk == workspace.pk
        assert call.kwargs["raise_on_error"] is True
        assert call.kwargs["raise_on_scope_too_large"] is True


@pytest.mark.django_db(transaction=True)
@override_settings(ANNOTATION_EXPORT_SYNC_MAX=50)
def test_worker_withholds_what_the_download_withholds(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    job = _make_job(seed["queue"], organization, workspace, user)

    with mock.patch(
        "model_hub.views.annotation_queues.SourceRecordingGate", _WithholdingGate
    ):
        response = auth_client.get(
            EXPORT_URL.format(queue_id=seed["queue"].id) + "?export_format=json"
        )
        assert response.status_code == status.HTTP_200_OK
        sync_rows = json.loads(json.dumps(_unwrap(response.data), cls=JSONEncoder))
        async_rows = _render_rows(job)

    assert async_rows == sync_rows
    assert len(async_rows) == 3
    for row in async_rows:
        assert row["item_notes"] == WITHHELD
        assert row["annotations"] == []


@pytest.mark.django_db(transaction=True)
@override_settings(ANNOTATION_EXPORT_SYNC_MAX=50)
def test_unavailable_recordings_fail_both_paths_and_store_nothing(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    job = _make_job(seed["queue"], organization, workspace, user)

    with (
        mock.patch(
            "model_hub.views.annotation_queues.resolve_source_content",
            side_effect=SourceRecordingsUnavailable("no verdict"),
        ),
        mock.patch("model_hub.tasks.annotation_export._store_export_file") as store,
    ):
        response = auth_client.get(
            EXPORT_URL.format(queue_id=seed["queue"].id) + "?export_format=json"
        )
        with pytest.raises(QueueExportUnavailable):
            export_annotation_queue_async._original_func(str(job.id))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    store.assert_not_called()
    job.refresh_from_db()
    assert job.status == AnnotationExportJobStatus.FAILED.value
    assert job.error == QUEUE_EXPORT_RETRY_MESSAGE
    assert job.file_url is None


@pytest.mark.django_db(transaction=True)
def test_job_without_its_organization_fails_without_a_file(
    organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=2
    )
    job = _make_job(seed["queue"], organization, workspace, user)
    # What the organization's deletion (SET_NULL) leaves behind, written
    # directly so no save-time default can fill the organization back in.
    AnnotationExportJob.objects.filter(pk=job.pk).update(organization=None)

    with mock.patch("model_hub.tasks.annotation_export._store_export_file") as store:
        with pytest.raises(ValueError):
            export_annotation_queue_async._original_func(str(job.id))

    store.assert_not_called()
    job.refresh_from_db()
    assert job.status == AnnotationExportJobStatus.FAILED.value
    assert job.file_url is None


@pytest.mark.django_db(transaction=True)
@override_settings(ANNOTATION_EXPORT_SYNC_MAX=1)
def test_scheduled_job_records_the_request_scope(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=2
    )
    with mock.patch(
        "tfc.temporal.drop_in.runner.start_activity_sync",
        return_value="export-scope-workflow",
    ):
        response = auth_client.get(
            EXPORT_URL.format(queue_id=seed["queue"].id) + "?export_format=json"
        )

    assert response.status_code == status.HTTP_202_ACCEPTED
    job = AnnotationExportJob.objects.get(queue=seed["queue"])
    assert job.organization_id == organization.pk
    assert job.workspace_id == workspace.pk
    assert job.created_by_id == user.pk
