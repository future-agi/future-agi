"""Tests verifying unchanged scores are not marked edited on re-submit."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.annotation_queues import AnnotationQueueLabel
from model_hub.models.score import Score
from model_hub.tests.test_annotation_submit_e2e import (
    _create_text_label,
    _create_trace,
    _create_trace_project,
    _create_trace_queue,
    _submit_url,
)


@pytest.mark.django_db
def test_resubmit_only_updates_changed_scores_and_preserves_unchanged_timestamps(
    auth_client,
    organization,
    workspace,
    user,
):
    label_a = _create_text_label(organization, workspace, name="Summary")
    label_b = _create_text_label(organization, workspace, name="Tone")
    trace = _create_trace(_create_trace_project(organization, workspace))
    queue, item = _create_trace_queue(organization, workspace, user, trace, label_a)
    AnnotationQueueLabel.objects.create(queue=queue, label=label_b, required=True)

    initial_resp = auth_client.post(
        _submit_url(queue.id, item.id),
        {
            "annotations": [
                {"label_id": str(label_a.id), "value": {"text": "initial a"}},
                {"label_id": str(label_b.id), "value": {"text": "initial b"}},
            ]
        },
        format="json",
    )
    assert initial_resp.status_code == status.HTTP_200_OK, initial_resp.data

    earlier = timezone.now() - timedelta(seconds=10)
    Score.no_workspace_objects.filter(queue_item=item, deleted=False).update(
        created_at=earlier,
        updated_at=earlier,
    )

    resubmit_resp = auth_client.post(
        _submit_url(queue.id, item.id),
        {
            "annotations": [
                {"label_id": str(label_a.id), "value": {"text": "revised a"}},
                {"label_id": str(label_b.id), "value": {"text": "initial b"}},
            ]
        },
        format="json",
    )
    assert resubmit_resp.status_code == status.HTTP_200_OK, resubmit_resp.data

    score_a = Score.objects.get(queue_item=item, label=label_a, deleted=False)
    score_b = Score.objects.get(queue_item=item, label=label_b, deleted=False)

    assert score_a.value == {"text": "revised a"}
    assert len(score_a.value_history) == 1
    assert score_a.updated_at > earlier

    assert score_b.value == {"text": "initial b"}
    assert score_b.value_history == []
    assert score_b.updated_at == earlier


@pytest.mark.django_db
def test_resubmit_with_changed_notes_updates_only_that_score(
    auth_client,
    organization,
    workspace,
    user,
):
    label_a = _create_text_label(organization, workspace, name="Label A")
    label_b = _create_text_label(organization, workspace, name="Label B")
    label_a.allow_notes = True
    label_a.save(update_fields=["allow_notes"])
    label_b.allow_notes = True
    label_b.save(update_fields=["allow_notes"])

    trace = _create_trace(_create_trace_project(organization, workspace))
    queue, item = _create_trace_queue(organization, workspace, user, trace, label_a)
    AnnotationQueueLabel.objects.create(queue=queue, label=label_b, required=True)

    first = auth_client.post(
        _submit_url(queue.id, item.id),
        {
            "annotations": [
                {
                    "label_id": str(label_a.id),
                    "value": {"text": "same a"},
                    "notes": "note a",
                },
                {
                    "label_id": str(label_b.id),
                    "value": {"text": "same b"},
                    "notes": "note b",
                },
            ]
        },
        format="json",
    )
    assert first.status_code == status.HTTP_200_OK, first.data

    earlier = timezone.now() - timedelta(seconds=10)
    Score.no_workspace_objects.filter(queue_item=item, deleted=False).update(
        created_at=earlier,
        updated_at=earlier,
    )

    second = auth_client.post(
        _submit_url(queue.id, item.id),
        {
            "annotations": [
                {
                    "label_id": str(label_a.id),
                    "value": {"text": "same a"},
                    "notes": "note a",
                },
                {
                    "label_id": str(label_b.id),
                    "value": {"text": "same b"},
                    "notes": "updated note b",
                },
            ]
        },
        format="json",
    )
    assert second.status_code == status.HTTP_200_OK, second.data

    score_a = Score.objects.get(queue_item=item, label=label_a, deleted=False)
    score_b = Score.objects.get(queue_item=item, label=label_b, deleted=False)

    assert score_a.updated_at == earlier
    assert score_b.notes == "updated note b"
    assert score_b.updated_at > earlier
