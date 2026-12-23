"""Regression tests for annotation queue export-to-dataset cap and atomicity."""

from __future__ import annotations

import uuid
from unittest import mock

import pytest
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext, override_settings
from rest_framework import status

from model_hub.models.annotation_queues import QueueItem
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    QueueItemStatus,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.test_annotation_export_batch_cap import (
    _build_dataset_queue,
    _build_trace_queue,
    _cell_queries,
    _unwrap,
)

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

EXPORT_TO_DATASET_URL = "/model-hub/annotation-queues/{queue_id}/export-to-dataset/"


def _seed_target_dataset(*, organization, workspace, user):
    dataset = Dataset.objects.create(
        name=f"target dataset {uuid.uuid4().hex[:8]}",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
        user=user,
    )
    col = Column.objects.create(
        name="existing_col",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.column_config = {
        str(col.id): {"is_frozen": False, "is_visible": True},
    }
    dataset.save(update_fields=["column_order", "column_config"])
    row = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(dataset=dataset, row=row, column=col, value="existing")
    return dataset, col


def test_export_to_dataset_failure_after_create_leaves_no_dataset(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    QueueItem.objects.filter(queue=seed["queue"]).update(
        status=QueueItemStatus.COMPLETED.value
    )
    url = EXPORT_TO_DATASET_URL.format(queue_id=seed["queue"].id)
    payload = {"dataset_name": "atomic-export", "status_filter": "all"}

    prev_raise = auth_client.raise_request_exception
    try:
        auth_client.raise_request_exception = False
        with mock.patch.object(
            Cell.objects, "bulk_create", side_effect=DatabaseError("boom")
        ):
            failed_resp = auth_client.post(url, payload, format="json")
    finally:
        auth_client.raise_request_exception = prev_raise

    assert failed_resp.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not Dataset.objects.filter(
        name="atomic-export", organization=organization, deleted=False
    ).exists()
    assert not Column.objects.filter(dataset__name="atomic-export").exists()
    assert not Row.objects.filter(dataset__name="atomic-export").exists()

    retry_resp = auth_client.post(url, payload, format="json")
    assert retry_resp.status_code == status.HTTP_200_OK, retry_resp.data
    assert _unwrap(retry_resp.data)["rows_created"] == 3


def test_export_to_dataset_existing_dataset_failure_adds_no_rows(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    target, existing_col = _seed_target_dataset(
        organization=organization, workspace=workspace, user=user
    )
    url = EXPORT_TO_DATASET_URL.format(queue_id=seed["queue"].id)
    payload = {"dataset_id": str(target.id), "status_filter": "all"}

    prev_raise = auth_client.raise_request_exception
    try:
        auth_client.raise_request_exception = False
        with mock.patch.object(
            Cell.objects, "bulk_create", side_effect=DatabaseError("boom")
        ):
            failed_resp = auth_client.post(url, payload, format="json")
    finally:
        auth_client.raise_request_exception = prev_raise

    assert failed_resp.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR
    target.refresh_from_db()
    assert Row.objects.filter(dataset=target, deleted=False).count() == 1
    assert Column.objects.filter(dataset=target, deleted=False).count() == 1
    assert target.column_order == [str(existing_col.id)]


@override_settings(ANNOTATION_EXPORT_SYNC_MAX=2)
def test_export_to_dataset_over_cap_refuses_before_writing(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    url = EXPORT_TO_DATASET_URL.format(queue_id=seed["queue"].id)
    payload = {"dataset_name": "big-export", "status_filter": "all"}

    with CaptureQueriesContext(connection) as cap:
        resp = auth_client.post(url, payload, format="json")

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "limited to 2 items" in str(resp.data)
    assert not Dataset.objects.filter(
        name="big-export", organization=organization, deleted=False
    ).exists()
    assert _cell_queries(cap) == []

    second_resp = auth_client.post(url, payload, format="json")
    assert second_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "limited to 2 items" in str(second_resp.data)
    assert "already exists" not in str(second_resp.data).lower()


@override_settings(ANNOTATION_EXPORT_SYNC_MAX=2)
def test_export_to_dataset_over_cap_trace_queue_reads_no_clickhouse(
    auth_client, organization, workspace, user
):
    seed = _build_trace_queue(
        organization=organization, workspace=workspace, user=user, n_items=3
    )
    url = EXPORT_TO_DATASET_URL.format(queue_id=seed["queue"].id)

    with (
        mock.patch(
            "model_hub.views.annotation_queues.CollectorSourceCache.for_items"
        ) as cache_mock,
        mock.patch("tracer.services.clickhouse.v2.get_reader") as reader_mock,
    ):
        resp = auth_client.post(
            url,
            {"dataset_name": "big-trace-export", "status_filter": "all"},
            format="json",
        )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert "limited to 2 items" in str(resp.data)
    cache_mock.assert_not_called()
    reader_mock.assert_not_called()


@override_settings(ANNOTATION_EXPORT_SYNC_MAX=2)
def test_export_to_dataset_over_cap_existing_dataset_adds_no_rows(
    auth_client, organization, workspace, user
):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    target, _ = _seed_target_dataset(
        organization=organization, workspace=workspace, user=user
    )
    url = EXPORT_TO_DATASET_URL.format(queue_id=seed["queue"].id)

    resp = auth_client.post(
        url,
        {"dataset_id": str(target.id), "status_filter": "all"},
        format="json",
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert Row.objects.filter(dataset=target, deleted=False).count() == 1


@override_settings(ANNOTATION_EXPORT_SYNC_MAX=3)
def test_export_to_dataset_at_cap_succeeds(auth_client, organization, workspace, user):
    seed = _build_dataset_queue(
        organization=organization, workspace=workspace, user=user, n_rows=3
    )
    url = EXPORT_TO_DATASET_URL.format(queue_id=seed["queue"].id)

    resp = auth_client.post(
        url,
        {"dataset_name": "at-cap-export", "status_filter": "all"},
        format="json",
    )

    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert _unwrap(resp.data)["rows_created"] == 3
