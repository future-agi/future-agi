"""Regression tests pinning project-scoped keying for collector-span Score and SpanNotes reads."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models import Organization, User
from model_hub.models.annotation_queues import QueueItemSourceType
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import PROJECT_TYPES, Project
from tracer.models.span_notes import SpanNotes
from tracer.models.trace import Trace
from tracer.views.annotation import TraceAnnotationView
from tracer.views.observation_span import _get_annotations_count, fetch_annotation_count


def _make_label(org, name: str):
    return AnnotationsLabels.objects.create(
        name=name,
        type="text",
        organization=org,
    )


def _make_project(org, workspace, name: str):
    return Project.objects.create(
        name=name,
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type=PROJECT_TYPES[0][0],
    )


def _make_span(project, name: str):
    trace = Trace.objects.create(project=project)
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name=name,
        observation_type="llm",
        start_time=timezone.now(),
        end_time=timezone.now(),
        status="OK",
    )


@pytest.mark.django_db
def test_score_readers_isolate_collector_scores_by_span_and_project(
    organization, workspace, user
):
    project_a = _make_project(organization, workspace, "Project A")
    project_b = _make_project(organization, workspace, "Project B")
    span_a = _make_span(project_a, "root-a")

    label_a = _make_label(organization, f"lbl-a-{uuid.uuid4().hex[:6]}")
    label_b = _make_label(organization, f"lbl-b-{uuid.uuid4().hex[:6]}")
    label_legacy = _make_label(organization, f"lbl-legacy-{uuid.uuid4().hex[:6]}")

    Score.objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span_a.id,
        label=label_a,
        value={"text": "project-a"},
        annotator=user,
        organization=organization,
        workspace=workspace,
        tracer_project_id=project_a.id,
    )
    Score.objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span_a.id,
        label=label_legacy,
        value={"text": "legacy-null"},
        annotator=user,
        organization=organization,
        workspace=workspace,
        tracer_project_id=None,
    )
    # Colliding span_id score owned by project_b must not attach to project_a reads.
    Score.objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span_a.id,
        label=label_b,
        value={"text": "project-b-collision"},
        annotator=user,
        organization=organization,
        workspace=workspace,
        tracer_project_id=project_b.id,
    )

    assert _get_annotations_count(span_a) == 2
    assert fetch_annotation_count([span_a.id], project_id=project_a.id) == {
        span_a.id: 2
    }
    assert fetch_annotation_count([span_a.id], project_id=project_b.id) == {
        span_a.id: 1
    }

    request = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=workspace,
    )
    viewset = TraceAnnotationView()
    pg_annotations = viewset._get_annotations_from_postgres(
        request,
        str(span_a.id),
        None,
        [],
        [],
    )
    names = {row["annotation_label_name"] for row in pg_annotations}
    assert label_a.name in names
    assert label_legacy.name in names
    assert label_b.name not in names


@pytest.mark.django_db
def test_span_notes_pg_reader_excludes_other_organization_notes_on_same_span_id(
    organization, workspace, user
):
    other_org = Organization.objects.create(name="Other Notes Org")
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=other_org,
    )
    project_a = _make_project(organization, workspace, "Notes Project A")
    span_a = _make_span(project_a, "notes-span")

    SpanNotes.objects.create(
        span_id=span_a.id,
        notes="own org note",
        created_by_user=user,
        created_by_annotator=str(user.id),
    )
    SpanNotes.objects.create(
        span_id=span_a.id,
        notes="foreign org colliding note",
        created_by_user=other_user,
        created_by_annotator=str(other_user.id),
    )

    request = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=workspace,
    )
    notes = TraceAnnotationView._get_notes_from_pg(request, str(span_a.id))
    assert [n["notes"] for n in notes] == ["own org note"]
