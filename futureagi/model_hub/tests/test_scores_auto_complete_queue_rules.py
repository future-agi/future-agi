"""Tests for queue completion rules in _auto_complete_queue_items."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.views.scores import _auto_complete_queue_items
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace


def _setup_queue_and_span(*, annotations_required: int, requires_review: bool):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Org {suffix}")
    ws = Workspace.objects.create(name=f"WS {suffix}", organization=org)
    user1 = User.objects.create_user(
        email=f"u1-{suffix}@example.com", password="pw", organization=org
    )
    user2 = User.objects.create_user(
        email=f"u2-{suffix}@example.com", password="pw", organization=org
    )
    project = Project.objects.create(
        name=f"Proj {suffix}",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    now = timezone.now()
    trace = Trace.objects.create(
        project=project,
        name=f"Trace {suffix}",
        input={},
        output={},
    )
    span = ObservationSpan.objects.create(
        id=f"span_{suffix}",
        trace=trace,
        project=project,
        name="root",
        observation_type="llm",
        start_time=now - timedelta(seconds=1),
        end_time=now,
        input={},
        output={},
    )
    label = AnnotationsLabels.objects.create(
        name=f"Quality {suffix}",
        type=AnnotationTypeChoices.NUMERIC.value,
        organization=org,
        workspace=ws,
        settings={
            "min": 0,
            "max": 10,
            "step_size": 1,
            "display_type": "slider",
        },
    )
    queue = AnnotationQueue.objects.create(
        name=f"Queue {suffix}",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=org,
        workspace=ws,
        project=project,
        created_by=user1,
        annotations_required=annotations_required,
        requires_review=requires_review,
    )
    AnnotationQueueLabel.objects.create(
        queue=queue, label=label, order=0, required=True
    )
    for member in (user1, user2):
        AnnotationQueueAnnotator.objects.get_or_create(
            queue=queue,
            user=member,
            defaults={
                "role": AnnotatorRole.ANNOTATOR.value,
                "roles": [AnnotatorRole.ANNOTATOR.value],
            },
        )
    item = QueueItem.objects.create(
        queue=queue,
        source_type="observation_span",
        observation_span=span,
        organization=org,
        workspace=ws,
        project=project,
        status=QueueItemStatus.PENDING.value,
    )
    return org, ws, project, span, label, queue, item, user1, user2


def _add_score(org, ws, project, span, label, item, annotator, val):
    return Score.objects.create(
        organization=org,
        workspace=ws,
        observation_span=span,
        tracer_project_id=project.id,
        label=label,
        annotator=annotator,
        source_type="observation_span",
        score_source="human",
        queue_item=item,
        value={"value": val},
    )


@pytest.mark.django_db
def test_auto_complete_respects_annotations_required():
    org, ws, project, span, label, _q, item, user1, user2 = _setup_queue_and_span(
        annotations_required=2, requires_review=False
    )
    _add_score(org, ws, project, span, label, item, user1, 4)
    _auto_complete_queue_items("observation_span", span, user1)
    item.refresh_from_db()
    assert item.status == QueueItemStatus.IN_PROGRESS.value

    _add_score(org, ws, project, span, label, item, user2, 5)
    _auto_complete_queue_items("observation_span", span, user2)
    item.refresh_from_db()
    assert item.status == QueueItemStatus.COMPLETED.value


@pytest.mark.django_db
def test_auto_complete_sets_pending_review_when_requires_review_enabled():
    org, ws, project, span, label, _q, item, user1, _u2 = _setup_queue_and_span(
        annotations_required=1, requires_review=True
    )
    _add_score(org, ws, project, span, label, item, user1, 4)
    _auto_complete_queue_items("observation_span", span, user1)
    item.refresh_from_db()
    assert item.status == QueueItemStatus.IN_PROGRESS.value
    assert item.review_status == "pending_review"
