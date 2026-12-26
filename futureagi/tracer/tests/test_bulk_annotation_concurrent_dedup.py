"""Tests ensuring bulk annotation score writes deduplicate under concurrent retries."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.views.annotation import BulkAnnotationView


@pytest.mark.django_db
def test_save_data_converts_raced_duplicate_create_into_single_updated_score():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    user = User.objects.create(
        email=f"annotator-{uuid.uuid4().hex[:6]}@example.com",
        organization=org,
        is_active=True,
    )
    project = Project.no_workspace_objects.create(
        name=f"proj-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.no_workspace_objects.create(
        project=project,
        name="t1",
        external_id=f"tr-{uuid.uuid4().hex[:10]}",
    )
    span = ObservationSpan.no_workspace_objects.create(
        id=f"sp-{uuid.uuid4().hex[:10]}",
        project=project,
        trace=trace,
        org_id=org.id,
        name="span-1",
        observation_type="llm",
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name=f"score-{uuid.uuid4().hex[:6]}",
        type=AnnotationTypeChoices.NUMERIC.value,
        organization=org,
        workspace=ws,
        project=project,
        settings={
            "min": 0,
            "max": 10,
            "step_size": 1,
            "display_type": "slider",
        },
    )

    # Simulate two concurrent requests that both prefetched before either wrote
    # and therefore both built an unsaved Score in annotations_to_create.
    first_score = Score(
        observation_span_id=span.pk,
        label=label,
        annotator=user,
        source_type="observation_span",
        value={"float_value": 3.0},
        score_source="human",
        organization=org,
        workspace=ws,
        trace_id=trace.id,
        tracer_project_id=project.id,
    )
    second_score = Score(
        observation_span_id=span.pk,
        label=label,
        annotator=user,
        source_type="observation_span",
        value={"float_value": 5.0},
        score_source="human",
        organization=org,
        workspace=ws,
        trace_id=trace.id,
        tracer_project_id=project.id,
    )

    view = BulkAnnotationView()
    with (
        patch("tracer.views.annotation._auto_create_queue_items_for_default_queues"),
        patch("tracer.views.annotation._auto_complete_queue_items"),
    ):
        res1 = view._save_data([first_score], [], [], user, {str(span.pk): span})
        res2 = view._save_data([second_score], [], [], user, {str(span.pk): span})

    assert res1["annotations_created"] == 1
    assert res1["annotations_updated"] == 0
    assert res2["annotations_created"] == 0
    assert res2["annotations_updated"] == 1

    scores = list(
        Score.objects.filter(
            observation_span_id=span.pk,
            label=label,
            annotator=user,
            organization=org,
            deleted=False,
        )
    )
    assert len(scores) == 1
    assert scores[0].value == {"float_value": 5.0}
    assert len(scores[0].value_history or []) == 1

    # Duplicate unsaved scores in a single _save_data call also collapse cleanly.
    dup_a = Score(
        observation_span_id=span.pk,
        label=label,
        annotator=user,
        source_type="observation_span",
        value={"float_value": 6.0},
        score_source="human",
        organization=org,
        workspace=ws,
        trace_id=trace.id,
        tracer_project_id=project.id,
    )
    dup_b = Score(
        observation_span_id=span.pk,
        label=label,
        annotator=user,
        source_type="observation_span",
        value={"float_value": 7.0},
        score_source="human",
        organization=org,
        workspace=ws,
        trace_id=trace.id,
        tracer_project_id=project.id,
    )
    with (
        patch("tracer.views.annotation._auto_create_queue_items_for_default_queues"),
        patch("tracer.views.annotation._auto_complete_queue_items"),
    ):
        res3 = view._save_data([dup_a, dup_b], [], [], user, {str(span.pk): span})
    assert res3["annotations_created"] == 0
    assert res3["annotations_updated"] == 1
    scores[0].refresh_from_db()
    assert scores[0].value == {"float_value": 7.0}
