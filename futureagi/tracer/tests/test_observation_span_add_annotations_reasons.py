"""Tests for per-label failed_reasons in observation-span add_annotations."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.utils import timezone

from model_hub.models.annotation_queues import AnnotationQueue
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.utils.annotation_queue_helpers import (
    DEFAULT_QUEUE_ARCHIVED_MESSAGE,
    DefaultQueueArchived,
)

pytestmark = pytest.mark.django_db

ADD_ANNOTATIONS_URL = "/tracer/observation-span/add_annotations/"
RESOLVE_QUEUE_ITEM = (
    "model_hub.utils.annotation_queue_helpers.resolve_default_queue_item_for_source"
)


def test_add_annotations_returns_validation_reason_for_out_of_range_numeric_value(
    auth_client, observation_span, organization
):
    label = AnnotationsLabels.objects.create(
        name="Score",
        type="numeric",
        organization=organization,
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )
    response = auth_client.post(
        ADD_ANNOTATIONS_URL,
        {
            "observation_span_id": str(observation_span.id),
            "annotation_values": {str(label.id): 99},
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["failed_labels"] == [str(label.id)]
    assert result["success_labels"] == []
    assert str(label.id) in result["failed_reasons"]
    assert "10" in result["failed_reasons"][str(label.id)]


def test_add_annotations_restores_the_archived_default_queue(
    auth_client, observation_span, organization
):
    label = AnnotationsLabels.objects.create(
        name="Review",
        type="text",
        organization=organization,
    )
    first = auth_client.post(
        ADD_ANNOTATIONS_URL,
        {
            "observation_span_id": str(observation_span.id),
            "annotation_values": {str(label.id): "ok"},
        },
        format="json",
    )
    assert first.status_code == 200, first.data
    assert first.data["result"]["failed_labels"] == []
    assert first.data["result"]["failed_reasons"] == {}

    queue = AnnotationQueue.objects.get(
        project=observation_span.project, is_default=True
    )
    AnnotationQueue.objects.filter(pk=queue.pk).update(
        deleted=True, deleted_at=timezone.now()
    )

    second = auth_client.post(
        ADD_ANNOTATIONS_URL,
        {
            "observation_span_id": str(observation_span.id),
            "annotation_values": {str(label.id): "updated"},
        },
        format="json",
    )
    assert second.status_code == 200, second.data
    result = second.data["result"]
    assert result["success_labels"] == [str(label.id)]
    assert result["failed_labels"] == []
    assert result["failed_reasons"] == {}
    assert AnnotationQueue.all_objects.get(pk=queue.pk).deleted is False


def test_add_annotations_returns_archived_queue_reason(
    auth_client, observation_span, organization
):
    label = AnnotationsLabels.objects.create(
        name="Review",
        type="text",
        organization=organization,
    )
    with patch(RESOLVE_QUEUE_ITEM, side_effect=DefaultQueueArchived()):
        response = auth_client.post(
            ADD_ANNOTATIONS_URL,
            {
                "observation_span_id": str(observation_span.id),
                "annotation_values": {str(label.id): "ok"},
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["failed_labels"] == [str(label.id)]
    assert result["success_labels"] == []
    assert result["failed_reasons"] == {str(label.id): DEFAULT_QUEUE_ARCHIVED_MESSAGE}


def test_add_annotations_returns_reason_when_default_queue_scope_missing(
    auth_client, observation_span, organization
):
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type="text",
        organization=organization,
    )
    with patch(RESOLVE_QUEUE_ITEM, return_value=None):
        response = auth_client.post(
            ADD_ANNOTATIONS_URL,
            {
                "observation_span_id": str(observation_span.id),
                "annotation_values": {str(label.id): "good"},
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["failed_labels"] == [str(label.id)]
    assert result["success_labels"] == []
    assert result["failed_reasons"] == {
        str(label.id): "No active default annotation queue is available for this span."
    }
