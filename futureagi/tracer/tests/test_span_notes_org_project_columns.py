"""Organization and project scoping columns on SpanNotes."""

import uuid
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.ai_model import AIModel
from model_hub.views.annotation_queues import _proven_org_span_notes, _span_note_rows
from tfc.constants.levels import Level
from tracer.management.commands.backfill_spannotes_org_project import (
    backfill_spannotes_org_project,
)
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes, span_notes_readable_in
from tracer.models.trace import Trace

pytestmark = pytest.mark.django_db


def _make_org_project(slug: str):
    org = Organization.objects.create(name=f"SpanNotes Org {slug}")
    project = Project.objects.create(
        name=f"SpanNotes Project {slug}",
        organization=org,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return org, project


def test_stamped_span_notes_isolate_multi_org_author_across_organizations():
    org_a, proj_a = _make_org_project("iso-a")
    org_b, _proj_b = _make_org_project("iso-b")
    multi_user = User.objects.create_user(
        email=f"multi-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        organization=org_a, user=multi_user, level=Level.ADMIN
    )
    OrganizationMembership.objects.create(
        organization=org_b, user=multi_user, level=Level.ADMIN
    )

    shared_span_id = str(uuid.uuid4())
    note_a = SpanNotes.objects.create(
        span_id=shared_span_id,
        organization=org_a,
        project=proj_a,
        notes="org-a confidential note",
        created_by_user=multi_user,
        created_by_annotator=multi_user.email,
    )

    org_a_ids = list(
        SpanNotes.objects.filter(
            span_notes_readable_in(org_a), span_id=shared_span_id
        ).values_list("id", flat=True)
    )
    org_b_ids = list(
        SpanNotes.objects.filter(
            span_notes_readable_in(org_b), span_id=shared_span_id
        ).values_list("id", flat=True)
    )

    assert org_a_ids == [note_a.id]
    assert org_b_ids == []


def test_legacy_unstamped_span_notes_preserve_author_membership_fallback():
    org_a, _proj_a = _make_org_project("legacy-a")
    org_b, _proj_b = _make_org_project("legacy-b")
    user_a = User.objects.create_user(
        email=f"legacy-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        organization=org_a, user=user_a, level=Level.MEMBER
    )

    span_id = str(uuid.uuid4())
    legacy_note = SpanNotes.objects.create(
        span_id=span_id,
        notes="legacy note without organization column",
        created_by_user=user_a,
        created_by_annotator=user_a.email,
    )
    assert legacy_note.organization_id is None
    assert legacy_note.project_id is None

    assert list(
        SpanNotes.objects.filter(
            span_notes_readable_in(org_a), span_id=span_id
        ).values_list("id", flat=True)
    ) == [legacy_note.id]
    assert (
        list(
            SpanNotes.objects.filter(
                span_notes_readable_in(org_b), span_id=span_id
            ).values_list("id", flat=True)
        )
        == []
    )


def test_legacy_span_notes_for_span_filters_stamped_notes_by_org_and_project():
    org_a, proj_a1 = _make_org_project("pin-a1")
    proj_a2 = Project.objects.create(
        name="SpanNotes Project pin-a2",
        organization=org_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    org_b, proj_b = _make_org_project("pin-b")
    multi_user = User.objects.create_user(
        email=f"pin-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org_a,
    )
    OrganizationMembership.objects.create(
        organization=org_a, user=multi_user, level=Level.ADMIN
    )
    OrganizationMembership.objects.create(
        organization=org_b, user=multi_user, level=Level.ADMIN
    )

    span_id = str(uuid.uuid4())
    note_a1 = SpanNotes.objects.create(
        span_id=span_id,
        organization=org_a,
        project=proj_a1,
        notes="project a1 note",
        created_by_user=multi_user,
        created_by_annotator=multi_user.email,
    )
    SpanNotes.objects.create(
        span_id=span_id,
        organization=org_a,
        project=proj_a2,
        notes="project a2 note",
        created_by_user=multi_user,
        created_by_annotator=multi_user.email,
    )
    SpanNotes.objects.create(
        span_id=span_id,
        organization=org_b,
        project=proj_b,
        notes="org b note",
        created_by_user=multi_user,
        created_by_annotator=multi_user.email,
    )

    visible_ids = list(
        _proven_org_span_notes(
            span_id,
            org_a,
            pinned_project_ids={proj_a1.id},
        ).values_list("id", flat=True)
    )
    assert visible_ids == [note_a1.id]

    row_ids = [
        row.id
        for row in _span_note_rows(
            SimpleNamespace(id=span_id),
            organization=org_a,
            pinned_project_ids={proj_a1.id},
        )
    ]
    assert row_ids == [note_a1.id]


def test_backfill_spannotes_org_project_batches_and_is_idempotent():
    org_a, proj_a = _make_org_project("bf-a")
    org_b, _proj_b = _make_org_project("bf-b")
    user_a = User.objects.create_user(
        email=f"bf-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org_a,
    )
    trace = Trace.objects.create(
        project=proj_a,
        name="Backfill Trace",
        metadata={},
        input={"prompt": "hi"},
        output={"response": "ok"},
    )
    spans = [
        ObservationSpan.objects.create(
            id=f"bf_span_{i}_{uuid.uuid4().hex[:8]}",
            project=proj_a,
            trace=trace,
            name=f"Span {i}",
            observation_type="llm",
            start_time=timezone.now(),
            end_time=timezone.now(),
            status="OK",
        )
        for i in range(3)
    ]
    unstamped = [
        SpanNotes.objects.create(
            span_id=span.id,
            notes=f"legacy {idx}",
            created_by_user=user_a,
            created_by_annotator=user_a.email,
        )
        for idx, span in enumerate(spans)
    ]
    unmapped = SpanNotes.objects.create(
        span_id=str(uuid.uuid4()),
        notes="collector-only unmapped note",
        created_by_user=user_a,
        created_by_annotator=user_a.email,
    )
    conflicting = SpanNotes.objects.create(
        span_id=spans[0].id,
        organization=org_b,
        notes="conflicting org note",
        created_by_user=user_a,
        created_by_annotator=user_a.email,
    )

    dry_stats = backfill_spannotes_org_project(batch_size=2, apply_changes=False)
    assert dry_stats["updated"] == 3
    assert dry_stats["skipped_unmapped"] >= 1
    assert dry_stats["skipped_conflict"] >= 1
    for note in unstamped:
        note.refresh_from_db()
        assert note.organization_id is None
        assert note.project_id is None

    call_command("backfill_spannotes_org_project", "--apply", "--batch-size", "2")
    for note in unstamped:
        note.refresh_from_db()
        assert note.organization_id == org_a.id
        assert note.project_id == proj_a.id

    unmapped.refresh_from_db()
    assert unmapped.organization_id is None
    assert unmapped.project_id is None
    conflicting.refresh_from_db()
    assert conflicting.organization_id == org_b.id
    assert conflicting.project_id is None

    rerun = backfill_spannotes_org_project(batch_size=2, apply_changes=True)
    assert rerun["updated"] == 0
