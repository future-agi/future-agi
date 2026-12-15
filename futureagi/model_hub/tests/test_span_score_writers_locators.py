"""Every span Score writer stamps denormalized trace_id and tracer_project_id."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    ItemAnnotation,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.utils import annotation_queue_helpers
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_annotation import TraceAnnotation

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _make_project_trace_spans(organization, workspace, count=1):
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="t-score-locators")
    spans = [
        ObservationSpan.objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            trace=trace,
            project=project,
            observation_type="llm",
            name=f"span-{idx}",
        )
        for idx in range(count)
    ]
    return project, trace, spans


def _make_text_label(organization, workspace, name="Quality"):
    return AnnotationsLabels.objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        type=AnnotationTypeChoices.TEXT.value,
        organization=organization,
        workspace=workspace,
        settings={"placeholder": "", "min_length": 0, "max_length": 1000},
    )


def _make_star_label(organization, workspace, name="Rating"):
    return AnnotationsLabels.objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        type=AnnotationTypeChoices.STAR.value,
        organization=organization,
        workspace=workspace,
        settings={"no_of_stars": 5},
    )


def _make_span_queue_item(
    organization,
    workspace,
    user,
    project,
    span,
    label,
    *,
    source_preview=None,
    set_item_project=True,
):
    queue = AnnotationQueue.objects.create(
        name=f"q-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        created_by=user,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        project=project if set_item_project else None,
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label)
    AnnotationQueueAnnotator.objects.get_or_create(
        queue=queue,
        user=user,
        defaults={"role": AnnotatorRole.MANAGER.value},
    )
    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span.id,
        organization=organization,
        workspace=workspace,
        project=project if set_item_project else None,
        status=QueueItemStatus.PENDING.value,
        source_preview=source_preview,
    )
    return queue, item


def test_queue_submit_annotations_stamps_trace_id_and_tracer_project_id_on_span_score(
    auth_client, organization, workspace, user, monkeypatch
):
    project, trace, [span_ch, span_legacy] = _make_project_trace_spans(
        organization, workspace, count=2
    )
    label = _make_text_label(organization, workspace)

    # First item resolves via ClickHouse span_notes_target (with item.project=None
    # to also prove tracer_project_id falls back from the resolved span).
    ch_span = SimpleNamespace(
        id=span_ch.id, trace_id=str(trace.id), project_id=project.id
    )
    monkeypatch.setattr(
        annotation_queue_helpers.CollectorSourceCache,
        "for_items",
        classmethod(
            lambda cls, items, **kw: SimpleNamespace(
                span=lambda sid: ch_span if str(sid) == str(span_ch.id) else None,
                trace_root=lambda tid: None,
            )
        ),
    )

    queue1, item1 = _make_span_queue_item(
        organization,
        workspace,
        user,
        project,
        span_ch,
        label,
        set_item_project=False,
    )
    resp1 = auth_client.post(
        f"/model-hub/annotation-queues/{queue1.id}/items/{item1.id}/annotations/submit/",
        {"annotations": [{"label_id": str(label.id), "value": "solid answer"}]},
        format="json",
    )
    assert resp1.status_code == status.HTTP_200_OK, resp1.data
    score1 = Score.no_workspace_objects.get(
        observation_span_id=span_ch.id, label=label, deleted=False
    )
    assert str(score1.trace_id) == str(trace.id)
    assert str(score1.tracer_project_id) == str(project.id)

    # Second item has no CH span & no source_preview, and updates an existing
    # legacy Score that was created with trace_id=None.
    queue2, item2 = _make_span_queue_item(
        organization, workspace, user, project, span_legacy, label, source_preview=None
    )
    Score.no_workspace_objects.create(
        observation_span_id=span_legacy.id,
        label=label,
        annotator=user,
        queue_item=item2,
        source_type="observation_span",
        value="old",
        score_source="human",
        organization=organization,
        workspace=workspace,
    )
    resp2 = auth_client.post(
        f"/model-hub/annotation-queues/{queue2.id}/items/{item2.id}/annotations/submit/",
        {"annotations": [{"label_id": str(label.id), "value": "updated answer"}]},
        format="json",
    )
    assert resp2.status_code == status.HTTP_200_OK, resp2.data
    score2 = Score.no_workspace_objects.get(
        observation_span_id=span_legacy.id, label=label, deleted=False
    )
    assert str(score2.trace_id) == str(trace.id)
    assert str(score2.tracer_project_id) == str(project.id)


def test_queue_import_annotations_stamps_trace_id_and_tracer_project_id_on_span_score(
    auth_client, organization, workspace, user
):
    project, trace, [span] = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    queue, item = _make_span_queue_item(
        organization,
        workspace,
        user,
        project,
        span,
        label,
        source_preview={"type": "observation_span", "trace_id": str(trace.id)},
    )

    resp = auth_client.post(
        f"/model-hub/annotation-queues/{queue.id}/items/{item.id}/annotations/import/",
        {"annotations": [{"label_id": str(label.id), "value": "imported span label"}]},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    score = Score.no_workspace_objects.get(
        observation_span_id=span.id, label=label, deleted=False
    )
    assert str(score.trace_id) == str(trace.id)
    assert str(score.tracer_project_id) == str(project.id)


def test_bulk_annotation_view_stamps_trace_id_and_tracer_project_id_on_create_and_update(
    auth_client, organization, workspace, user
):
    project, trace, [span1, span2] = _make_project_trace_spans(
        organization, workspace, count=2
    )
    label = _make_text_label(organization, workspace)

    # Pre-create a legacy Score on span2 missing trace_id and tracer_project_id.
    Score.no_workspace_objects.create(
        observation_span=span2,
        label=label,
        annotator=user,
        source_type="observation_span",
        value={"text": "before"},
        score_source="human",
        organization=organization,
        workspace=workspace,
    )

    resp = auth_client.post(
        "/tracer/bulk-annotation/",
        {
            "records": [
                {
                    "observation_span_id": span1.id,
                    "annotations": [
                        {"annotation_label_id": str(label.id), "value": "first span"}
                    ],
                },
                {
                    "observation_span_id": span2.id,
                    "annotations": [
                        {"annotation_label_id": str(label.id), "value": "second span"}
                    ],
                },
            ]
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data

    s1 = Score.no_workspace_objects.get(
        observation_span_id=span1.id, label=label, deleted=False
    )
    s2 = Score.no_workspace_objects.get(
        observation_span_id=span2.id, label=label, deleted=False
    )
    assert str(s1.trace_id) == str(trace.id)
    assert str(s1.tracer_project_id) == str(project.id)
    assert str(s2.trace_id) == str(trace.id)
    assert str(s2.tracer_project_id) == str(project.id)


def test_observation_span_add_annotations_stamps_trace_id_and_tracer_project_id(
    auth_client, organization, workspace
):
    project, trace, [span] = _make_project_trace_spans(organization, workspace)
    label = _make_star_label(organization, workspace)

    resp = auth_client.post(
        "/tracer/observation-span/add_annotations/",
        {
            "observation_span_id": span.id,
            "annotation_values": {str(label.id): 5},
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    score = Score.no_workspace_objects.get(
        observation_span_id=span.id, label=label, deleted=False
    )
    assert str(score.trace_id) == str(trace.id)
    assert str(score.tracer_project_id) == str(project.id)


def test_backfill_scores_trace_annotations_stamps_trace_id_and_tracer_project_id(
    organization, workspace, user
):
    project, trace, [span] = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    TraceAnnotation.objects.create(
        observation_span=span,
        annotation_label=label,
        user=user,
        annotation_value="legacy span annotation",
    )
    label_trace = _make_text_label(organization, workspace, name="TraceQuality")
    TraceAnnotation.objects.create(
        trace=trace,
        annotation_label=label_trace,
        user=user,
        annotation_value="legacy trace annotation",
    )

    call_command("backfill_scores", "--source=trace")

    span_score = Score.no_workspace_objects.get(
        observation_span_id=span.id, label=label, deleted=False
    )
    assert str(span_score.trace_id) == str(trace.id)
    assert str(span_score.tracer_project_id) == str(project.id)

    trace_score = Score.no_workspace_objects.get(
        trace_id=trace.id,
        observation_span__isnull=True,
        label=label_trace,
        deleted=False,
    )
    assert str(trace_score.tracer_project_id) == str(project.id)


def test_backfill_scores_item_annotations_stamps_trace_id_and_tracer_project_id(
    organization, workspace, user
):
    project, trace, [span] = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    _, item = _make_span_queue_item(organization, workspace, user, project, span, label)
    ItemAnnotation.objects.create(
        queue_item=item,
        label=label,
        annotator=user,
        value={"text": "legacy item annotation"},
        organization=organization,
    )

    call_command("backfill_scores", "--source=item")

    score = Score.no_workspace_objects.get(
        observation_span_id=span.id, label=label, deleted=False
    )
    assert str(score.trace_id) == str(trace.id)
    assert str(score.tracer_project_id) == str(project.id)


def test_backfill_scores_null_annotator_multi_span_same_trace_avoids_constraint_error(
    organization, workspace
):
    project, trace, [span1, span2] = _make_project_trace_spans(
        organization, workspace, count=2
    )
    label = _make_text_label(organization, workspace)
    TraceAnnotation.objects.create(
        observation_span=span1,
        annotation_label=label,
        user=None,
        annotation_value="auto span 1",
    )
    TraceAnnotation.objects.create(
        observation_span=span2,
        annotation_label=label,
        user=None,
        annotation_value="auto span 2",
    )

    call_command("backfill_scores", "--source=trace")

    s1 = Score.no_workspace_objects.get(
        observation_span_id=span1.id, label=label, deleted=False
    )
    s2 = Score.no_workspace_objects.get(
        observation_span_id=span2.id, label=label, deleted=False
    )
    assert str(s1.tracer_project_id) == str(project.id)
    assert str(s2.tracer_project_id) == str(project.id)
    assert s1.trace_id is None
    assert s2.trace_id is None


def _no_tenant_resolution(monkeypatch):
    """Force the Postgres fallback: the tenant-scoped resolver finds nothing
    (no ClickHouse copy, or a swallowed ClickHouse read error)."""
    monkeypatch.setattr(
        annotation_queue_helpers,
        "resolve_source_object",
        lambda *args, **kwargs: None,
    )


def test_queue_import_does_not_stamp_trace_from_another_projects_span_row(
    auth_client, organization, workspace, user, monkeypatch
):
    """Item pinned to P1; the span id exists in Postgres only under P2."""
    _no_tenant_resolution(monkeypatch)
    project1, _trace1, _ = _make_project_trace_spans(organization, workspace)
    _project2, _trace2, [span_p2] = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    queue, item = _make_span_queue_item(
        organization, workspace, user, project1, span_p2, label
    )

    resp = auth_client.post(
        f"/model-hub/annotation-queues/{queue.id}/items/{item.id}/annotations/import/",
        {"annotations": [{"label_id": str(label.id), "value": "imported span label"}]},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    score = Score.no_workspace_objects.get(
        observation_span_id=span_p2.id, label=label, deleted=False
    )
    assert score.trace_id is None
    assert str(score.tracer_project_id) == str(project1.id)


def test_span_locators_without_item_project_ignore_span_row_in_other_workspace(
    organization, workspace, user, monkeypatch
):
    from accounts.models.workspace import Workspace

    _no_tenant_resolution(monkeypatch)
    other_workspace = Workspace.objects.create(
        name=f"Other Ws {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    _other_project, _other_trace, [span] = _make_project_trace_spans(
        organization, other_workspace
    )
    project, _trace, _ = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    _, item = _make_span_queue_item(
        organization, workspace, user, project, span, label, set_item_project=False
    )

    assert annotation_queue_helpers.span_locators_for_queue_item(
        item, organization=organization, workspace=workspace
    ) == (None, None)


def test_span_locators_without_item_project_ignore_row_with_other_cached_trace(
    organization, workspace, user, monkeypatch
):
    _no_tenant_resolution(monkeypatch)
    project, _trace, [span] = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    cached_trace_id = str(uuid.uuid4())
    _, item = _make_span_queue_item(
        organization,
        workspace,
        user,
        project,
        span,
        label,
        source_preview={"type": "observation_span", "trace_id": cached_trace_id},
        set_item_project=False,
    )

    assert annotation_queue_helpers.span_locators_for_queue_item(
        item, organization=organization, workspace=workspace
    ) == (cached_trace_id, None)


def test_span_locators_without_item_project_fill_from_same_workspace_span_row(
    organization, workspace, user, monkeypatch
):
    _no_tenant_resolution(monkeypatch)
    project, trace, [span] = _make_project_trace_spans(organization, workspace)
    label = _make_text_label(organization, workspace)
    _, item = _make_span_queue_item(
        organization, workspace, user, project, span, label, set_item_project=False
    )

    trace_id, tracer_project_id = annotation_queue_helpers.span_locators_for_queue_item(
        item, organization=organization, workspace=workspace
    )
    assert trace_id == str(trace.id)
    assert str(tracer_project_id) == str(project.id)
