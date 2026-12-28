"""The Topics buildout's data model (CONTRACT §2.1): the new settings and
topic columns default as the contract says, the facts tables keep one live
row per unit (and per unit and lens), soft-deleted rows free the key, and
topic edits stay append-only with the new operations."""

from __future__ import annotations

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from tracer.models.topics import (
    OUTCOME_BUCKET,
    AppendOnly,
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicConfig,
    TopicEdit,
    TopicEditOp,
    TopicMapLayout,
    TopicMapPoint,
    TopicReadingVerdict,
    TopicReviewItem,
    TopicSessionFact,
)

pytestmark = pytest.mark.django_db


def _fact(project, unit_id="s1", **fields):
    return TopicSessionFact.objects.create(
        project=project, unit="sessions", unit_id=unit_id, **fields
    )


def test_config_defaults(observe_project):
    config = TopicConfig.objects.create(project=observe_project)
    config.refresh_from_db()
    assert config.unit == "sessions"
    assert config.environment == ""
    assert config.reading_model == "fast"
    assert config.reading_mode == "model"
    assert config.credit_cap is None
    assert config.paused_reason == ""
    assert config.embed_model == ""
    assert config.enabled_at is None
    assert config.last_refit_at is None
    assert config.last_layout_at is None
    assert config.max_rereads == 2


def test_topic_and_review_item_defaults(observe_project):
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    topic.refresh_from_db()
    assert topic.position is None
    assert topic.root_cause == {}
    assert topic.expected_handoff is False
    assert topic.named_by == "model"
    assert topic.sort_progress == {}
    assert topic.examples == []
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="New",
        merge_suggestion=topic,
    )
    item.refresh_from_db()
    assert item.description == ""
    assert item.centroid == []
    assert item.embed_model == ""
    assert item.merge_suggestion_id == topic.id
    assert list(topic.review_suggestions.all()) == [item]


def test_a_unit_has_one_live_reading(observe_project):
    _fact(observe_project)
    with pytest.raises(IntegrityError), transaction.atomic():
        _fact(observe_project)


def test_a_deleted_reading_frees_the_unit(observe_project):
    first = _fact(observe_project)
    TopicSessionFact.all_objects.filter(pk=first.pk).update(
        deleted=True, deleted_at=timezone.now()
    )
    second = _fact(observe_project)
    assert second.pk != first.pk
    # Traces of the same id are another unit.
    TopicSessionFact.objects.create(
        project=observe_project, unit="traces", unit_id="s1"
    )


def test_fact_defaults(observe_project):
    fact = _fact(observe_project)
    fact.refresh_from_db()
    assert fact.outcome == "unclear"
    assert fact.reading_mode == "model"
    assert fact.reads == 1
    assert fact.sentiment is None
    assert fact.feeling == ""
    assert fact.quotes == [] and fact.embeddings == {} and fact.attrs == {}
    assert list(observe_project.topic_facts.all()) == [fact]


def test_a_unit_sits_once_per_lens(observe_project):
    fact = _fact(observe_project)
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    row = TopicAssignment.objects.create(
        project=observe_project,
        lens="want",
        fact=fact,
        unit_id=fact.unit_id,
        topic=topic,
        assigned_by="centroid",
    )
    TopicAssignment.objects.create(
        project=observe_project, lens="short", fact=fact, unit_id=fact.unit_id
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        TopicAssignment.objects.create(
            project=observe_project, lens="want", fact=fact, unit_id=fact.unit_id
        )
    assert list(topic.assignments.all()) == [row]
    assert set(fact.assignments.values_list("lens", flat=True)) == {"want", "short"}


def test_a_topic_deleted_for_good_leaves_its_units_in_other(observe_project):
    fact = _fact(observe_project)
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    row = TopicAssignment.objects.create(
        project=observe_project, lens="want", fact=fact, unit_id="s1", topic=topic
    )
    Topic.all_objects.filter(pk=topic.pk).delete()
    row.refresh_from_db()
    assert row.topic_id is None


def test_deleting_a_fact_takes_its_assignments_and_points(observe_project):
    fact = _fact(observe_project)
    TopicAssignment.objects.create(
        project=observe_project, lens="want", fact=fact, unit_id="s1"
    )
    TopicMapPoint.objects.create(
        project=observe_project, lens="want", fact=fact, unit_id="s1"
    )
    TopicReadingVerdict.objects.create(
        project=observe_project,
        lens="want",
        fact=fact,
        verdict="right",
        read_at=fact.read_at,
    )
    TopicSessionFact.all_objects.filter(pk=fact.pk).delete()
    assert not TopicAssignment.all_objects.exists()
    assert not TopicMapPoint.all_objects.exists()
    assert not TopicReadingVerdict.objects.exists()


def test_one_centroid_per_topic_and_version(observe_project):
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    TopicCentroid.objects.create(
        project=observe_project,
        lens="want",
        taxonomy_version=1,
        topic=topic,
        vector=[1.0],
    )
    TopicCentroid.objects.create(
        project=observe_project,
        lens="want",
        taxonomy_version=2,
        topic=topic,
        vector=[1.0],
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        TopicCentroid.objects.create(
            project=observe_project, lens="want", taxonomy_version=1, topic=topic
        )
    assert topic.centroids.count() == 2


def test_map_rows(observe_project):
    fact = _fact(observe_project)
    layout = TopicMapLayout.objects.create(
        project=observe_project, lens="want", layout_version="v1"
    )
    assert layout.point_count == 0 and layout.bounds == {}
    TopicMapPoint.objects.create(
        project=observe_project, lens="want", fact=fact, unit_id="s1", x=1, y=2, z=3
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        TopicMapPoint.objects.create(
            project=observe_project, lens="want", fact=fact, unit_id="s1"
        )
    assert list(fact.map_points.values_list("x", "y", "z")) == [(1.0, 2.0, 3.0)]


def test_new_edit_operations_are_recorded_and_stay_append_only(observe_project):
    for op in ("unmerge", "reorder", "mark_handoff", "undo"):
        assert op in TopicEditOp.values
    edit = TopicEdit.objects.create(project=observe_project, lens="want", op="reorder")
    edit.payload = {"order": []}
    with pytest.raises(AppendOnly):
        edit.save()
    with pytest.raises(AppendOnly):
        TopicEdit.objects.filter(pk=edit.pk).update(op="undo")
    with pytest.raises(AppendOnly):
        edit.delete()


def test_outcome_buckets():
    assert OUTCOME_BUCKET == {
        "resolved": "resolved",
        "partially_resolved": "partial",
        "escalated": "escalated",
        "unresolved": "unresolved",
        "abandoned": "unresolved",
        "unclear": "unclear",
    }
