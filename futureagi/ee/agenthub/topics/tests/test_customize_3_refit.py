"""The nightly refit of one lens (C5): ``refit()``, ``absorb_merged`` and
``mark_handoffs``.

Facts and assignments are real rows written through the store; the
embedding model is stubbed, so nothing leaves the process."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.topics import refit as refit_module
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicCentroid,
    TopicConfig,
    TopicConfigStatus,
    TopicEdit,
    TopicReviewItem,
    TopicReviewState,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.services.topics import analytics, night, store

pytestmark = pytest.mark.django_db

LENS = "want"
E1 = [1.0, 0.0, 0.0]
E2 = [0.0, 1.0, 0.0]
E3 = [0.0, 0.0, 1.0]


@pytest.fixture
def project(organization, workspace):
    made = Project.objects.create(
        name="Support bot",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    TopicConfig.objects.create(
        project=made, enabled=True, status=TopicConfigStatus.LIVE
    )
    return made


@pytest.fixture
def embedder(monkeypatch):
    """The current model is hash-v1; texts embed to E2 unless they say
    "first", which embeds to E1."""
    state = {"model": "hash-v1", "texts": []}

    def embed_texts(texts):
        state["texts"].extend(texts)
        vectors = np.array([E1 if "first" in t else E2 for t in texts], dtype=float)
        return vectors, state["model"]

    monkeypatch.setattr(refit_module.embed, "embed_texts", embed_texts)
    return state


_counter = {"n": 0}


def unit(
    project,
    vector,
    topic=None,
    *,
    assigned_by="centroid",
    model="hash-v1",
    outcome="resolved",
    days_ago=1,
    text="first thing",
    version=1,
):
    _counter["n"] += 1
    at = timezone.now() - timedelta(days=days_ago)
    fact = store.upsert_fact(
        project,
        "sessions",
        f"u-{_counter['n']}",
        started_at=at,
        last_seen_at=at,
        summary=text,
        lens_readings={LENS: {"answer": text, "label": text.title()}},
        outcome=outcome,
        embeddings={LENS: vector},
        embed_model=model,
        reading_mode="model",
        read_at=at,
    )
    store.assign(
        project,
        LENS,
        fact,
        str(topic.id) if topic else None,
        distance=0.1,
        assigned_by=assigned_by,
        taxonomy_version=version,
    )
    return fact


def setup_version(project, topics_vectors, model="hash-v1"):
    TopicTaxonomyVersion.objects.create(
        project=project,
        lens=LENS,
        version=1,
        source=TopicTaxonomySource.SETUP,
        frozen_at=timezone.now(),
        centroid_count=len(topics_vectors),
    )
    for topic, vector in topics_vectors:
        TopicCentroid.objects.create(
            project=project,
            lens=LENS,
            taxonomy_version=1,
            topic=topic,
            vector=vector,
            member_count=5,
            embed_model=model,
            frozen_at=timezone.now(),
        )


def centroid_of(project, topic, version):
    row = TopicCentroid.objects.get(
        project=project, lens=LENS, taxonomy_version=version, topic=topic
    )
    return np.asarray(row.vector, dtype=float)


def test_little_drift_writes_no_version(project, embedder):
    refunds = Topic.objects.create(project=project, lens=LENS, name="Refund status")
    setup_version(project, [(refunds, E1)])
    for _ in range(6):
        unit(project, E1, refunds)

    result = refit_module.refit(str(project.id), LENS)

    assert result == {"version": 1, "drifted": False, "topics": 1}
    assert not TopicTaxonomyVersion.objects.filter(project=project, version=2).exists()


def test_drift_writes_a_refit_version_keeping_ids_and_locked_vectors(project, embedder):
    moved = Topic.objects.create(project=project, lens=LENS, name="Refund status")
    locked = Topic.objects.create(
        project=project, lens=LENS, name="Gift cards", human_locked=True
    )
    setup_version(project, [(moved, E1), (locked, E3)])
    for _ in range(6):
        unit(project, E2, moved)
        unit(project, E2, locked)

    result = refit_module.refit(str(project.id), LENS)

    assert result == {"version": 2, "drifted": True, "topics": 2}
    version = TopicTaxonomyVersion.objects.get(project=project, lens=LENS, version=2)
    assert version.source == TopicTaxonomySource.REFIT
    assert version.centroid_count == 2
    assert np.allclose(centroid_of(project, moved, 2), E2)
    # A person's topic keeps its vector.
    assert np.allclose(centroid_of(project, locked, 2), E3)
    assert set(Topic.objects.filter(project=project).values_list("id", flat=True)) == {
        moved.id,
        locked.id,
    }


def test_only_centroid_sorted_members_of_the_model_are_averaged(project, embedder):
    topic = Topic.objects.create(project=project, lens=LENS, name="Refund status")
    setup_version(project, [(topic, E1)])
    for _ in range(5):
        unit(project, E2, topic)
        unit(project, E3, topic, assigned_by="human")
        unit(project, E3, topic, model="serving:other")

    refit_module.refit(str(project.id), LENS)

    assert np.allclose(centroid_of(project, topic, 2), E2)


def test_fewer_than_five_members_keep_the_old_vector(project, embedder):
    topic = Topic.objects.create(project=project, lens=LENS, name="Refund status")
    setup_version(project, [(topic, E1)])
    for _ in range(4):
        unit(project, E2, topic)
    assert refit_module.refit(str(project.id), LENS)["drifted"] is False


def test_a_new_embedding_model_rebuilds_every_centroid(project, embedder):
    topic = Topic.objects.create(project=project, lens=LENS, name="Refund status")
    setup_version(project, [(topic, E1)], model="serving:old")
    for _ in range(3):
        unit(project, E1, topic, model="serving:old", text="second thing")

    result = refit_module.refit(str(project.id), LENS)

    assert result["drifted"] is True
    row = TopicCentroid.objects.get(project=project, taxonomy_version=2, topic=topic)
    assert row.embed_model == "hash-v1"
    # Re-embedded from the members' "label. answer" texts.
    assert np.allclose(row.vector, E2)
    assert "Second Thing. second thing" in embedder["texts"]
    assert TopicConfig.objects.get(project=project).embed_model == "hash-v1"


def _merged(project, target, centroid, *, version, days_ago=0):
    item = TopicReviewItem.objects.create(
        project=project,
        lens=LENS,
        proposed_name="Price match",
        sessions=30,
        centroid=centroid,
        embed_model="hash-v1",
        state=TopicReviewState.MERGED,
        decided_at=timezone.now() - timedelta(days=days_ago),
    )
    TopicEdit.objects.create(
        project=project,
        lens=LENS,
        op="accept",
        payload={
            "review_id": str(item.id),
            "action": "merge",
            "topic_id": str(target.id),
        },
        taxonomy_version=version,
    )
    return item


def _row(project, fact):
    return store.assignments(project, LENS, include_other=True).get(fact=fact)


def test_absorb_merged_moves_close_unsorted_units_into_the_target(project):
    target = Topic.objects.create(project=project, lens=LENS, name="Discounts")
    stale_target = Topic.objects.create(project=project, lens=LENS, name="Old")
    _merged(project, target, E1, version=3)
    _merged(project, stale_target, E3, version=4, days_ago=100)
    close = unit(project, [0.95, 0.05, 0.0])
    person = unit(project, [0.95, 0.05, 0.0], assigned_by="human")
    far = unit(project, E2)
    near_stale = unit(project, E3)

    moved = refit_module.absorb_merged(project, LENS, timezone.now(), "hash-v1")

    assert moved == 1
    row = _row(project, close)
    assert str(row.topic_id) == str(target.id)
    assert row.assigned_by == "refit"
    assert row.taxonomy_version == 3
    assert _row(project, person).topic_id is None
    assert _row(project, far).topic_id is None
    # An item merged more than 90 days ago moves nothing.
    assert _row(project, near_stale).topic_id is None


def test_absorbing_moves_the_stamp_the_kept_reads_rest_on(project):
    """The merge itself drops the reads' copies as it is clicked; its
    sessions move later, with no topic or edit touched, so moving them drops
    the copies made in between. Moving none drops nothing."""
    target = Topic.objects.create(project=project, lens=LENS, name="Discounts")
    _merged(project, target, E1, version=3)
    unit(project, E2)
    before = analytics.lens_stamp(project, LENS)
    assert refit_module.absorb_merged(project, LENS, timezone.now(), "hash-v1") == 0
    assert analytics.lens_stamp(project, LENS) == before

    unit(project, [0.95, 0.05, 0.0])
    before = analytics.lens_stamp(project, LENS)
    assert refit_module.absorb_merged(project, LENS, timezone.now(), "hash-v1") == 1
    assert analytics.lens_stamp(project, LENS) != before


def test_in_the_nightly_run_a_merged_suggestions_units_wait_for_its_end(project):
    """Those that follow a person's own merge are seen at once, also then."""
    target = Topic.objects.create(project=project, lens=LENS, name="Discounts")
    item = _merged(project, target, E1, version=3)
    marked, near = unit(project, E2), unit(project, [0.95, 0.05, 0.0])
    store.mark_suggestion(project, LENS, [marked.pk], item.id)
    night.begin(project)
    now = timezone.now()

    moved = refit_module.absorb_merged(project, LENS, now, "hash-v1", tonight=True)

    assert moved == 2
    (place,) = night.waiting_for(project, LENS, target.pk)
    rows = [_row(project, fact) for fact in (marked, near)]
    assert {(row.topic_id, str(row.sub_topic_id)) for row in rows} == {(None, place)}
    # As a refit's moves, so that reopening the merge finds them.
    assert {(row.assigned_by, row.taxonomy_version) for row in rows} == {("refit", 3)}

    later = unit(project, [0.95, 0.05, 0.0])
    before = analytics.lens_stamp(project, LENS)
    assert refit_module.absorb_merged(project, LENS, now, "hash-v1") == 1
    assert _row(project, later).topic_id == target.pk
    assert analytics.lens_stamp(project, LENS) != before

    assert night.settle(project)
    night.end(project)
    rows = [_row(project, fact) for fact in (marked, near)]
    assert {(row.topic_id, row.sub_topic_id) for row in rows} == {(target.pk, None)}
    assert {(row.assigned_by, row.taxonomy_version) for row in rows} == {("refit", 3)}


def test_absorb_merged_leaves_out_a_unit_removed_since_it_was_loaded(
    project, monkeypatch
):
    target = Topic.objects.create(project=project, lens=LENS, name="Discounts")
    _merged(project, target, E1, version=3)
    gone, kept = unit(project, E1), unit(project, E1)
    lens_vector = refit_module._lens_vector

    def removed_meanwhile(fact, lens, model):
        if fact.pk == gone.pk:
            store.tombstone_units(str(project.id), [gone.unit_id])
        return lens_vector(fact, lens, model)

    monkeypatch.setattr(refit_module, "_lens_vector", removed_meanwhile)

    moved = refit_module.absorb_merged(project, LENS, timezone.now(), "hash-v1")

    assert moved == 1
    live = store.assignments(project, LENS)
    assert list(live.values_list("fact_id", flat=True)) == [kept.pk]


def test_a_merged_suggestion_brings_every_unit_it_was_found_in(project):
    """The units the nightly run grouped into a suggestion are marked on
    their reading: a merge moves all of them, with or without a vector,
    from Other and from a catch-all "Other" topic, never a person's, and
    never one already in a topic."""
    target = Topic.objects.create(project=project, lens=LENS, name="Discounts")
    catch_all = Topic.objects.create(project=project, lens=LENS, name="Other")
    elsewhere = Topic.objects.create(project=project, lens=LENS, name="Refunds")
    item = _merged(project, target, E1, version=3)
    far = unit(project, E2)
    no_vector = unit(project, [], model="")
    in_catch_all = unit(project, E3, catch_all)
    person = unit(project, E2, assigned_by="human")
    sorted_already = unit(project, E2, elsewhere)
    not_marked = unit(project, E2)
    members = [far, no_vector, in_catch_all, person, sorted_already]

    member_ids = [f.id for f in members]
    assert store.mark_suggestion(project, LENS, member_ids, item.id) == 5
    far.refresh_from_db()
    assert far.lens_readings[LENS]["suggestion"] == str(item.id)
    assert far.lens_readings[LENS]["answer"] == "first thing"
    claimable = store.suggestion_units(project, LENS, item.id)
    assert {row.fact_id for row in claimable} == {
        far.id,
        no_vector.id,
        in_catch_all.id,
    }

    moved = refit_module.absorb_merged(project, LENS, timezone.now(), "hash-v1")

    assert moved == 3
    for fact in (far, no_vector, in_catch_all):
        row = _row(project, fact)
        assert str(row.topic_id) == str(target.id)
        assert row.assigned_by == "refit"
        assert row.taxonomy_version == 3
    assert _row(project, person).topic_id is None
    assert str(_row(project, sorted_already).topic_id) == str(elsewhere.id)
    assert _row(project, not_marked).topic_id is None


def test_an_added_suggestion_takes_every_unit_it_was_found_in(project):
    """Adding a suggestion as a topic sorts the last 30 days into it; the
    units it was found in go to it whatever their vector, so it holds the
    island the map drew."""
    from tfc.temporal.topics import resort

    item = TopicReviewItem.objects.create(
        project=project, lens=LENS, proposed_name="Price match", sessions=3
    )
    added = Topic.objects.create(
        project=project,
        lens=LENS,
        name="Price match",
        origin="review",
        origin_ref={"review_id": str(item.id)},
    )
    marked = [unit(project, E2), unit(project, [], model=""), unit(project, E3)]
    left = unit(project, E2)
    store.mark_suggestion(project, LENS, [f.id for f in marked], item.id)
    now = timezone.now()
    window = (now - timedelta(days=30), now)

    moved = resort._claim_members(store, project, LENS, [added], window, 2, now)

    assert moved == 3
    for fact in marked:
        row = _row(project, fact)
        assert str(row.topic_id) == str(added.id)
        assert row.taxonomy_version == 2
    assert _row(project, left).topic_id is None


def test_absorb_merged_leaves_out_a_unit_removed_since_it_was_loaded(
    project, monkeypatch
):
    target = Topic.objects.create(project=project, lens=LENS, name="Discounts")
    _merged(project, target, E1, version=3)
    gone, kept = unit(project, E1), unit(project, E1)
    lens_vector = refit_module._lens_vector

    def removed_meanwhile(fact, lens, model):
        if fact.pk == gone.pk:
            store.tombstone_units(str(project.id), [gone.unit_id])
        return lens_vector(fact, lens, model)

    monkeypatch.setattr(refit_module, "_lens_vector", removed_meanwhile)

    moved = refit_module.absorb_merged(project, LENS, timezone.now(), "hash-v1")

    assert moved == 1
    live = store.assignments(project, LENS)
    assert list(live.values_list("fact_id", flat=True)) == [kept.pk]


def test_the_nightly_run_marks_a_hand_over_at_its_end(project, embedder):
    """A mark moves every page of the lens. It was left for the end in what
    the run keeps for 45 minutes, and lost when it took longer."""
    human = Topic.objects.create(project=project, lens=LENS, name="Talk to a human")
    setup_version(project, [(human, E1)])
    for _ in range(40):
        unit(project, E1, human, outcome="escalated")
    night.begin(project)

    refit_module.refit(str(project.id), LENS)

    human.refresh_from_db()
    assert not human.expected_handoff
    found = refit_module.handoffs_of(str(project.id), [LENS, "feel"])
    assert found == [str(human.id)]
    night.end(project, found)
    human.refresh_from_db()
    assert human.expected_handoff
    assert refit_module.handoffs_of(str(project.id), [LENS]) == []


def test_mark_handoffs_needs_the_words_and_mostly_escalated(project):
    human = Topic.objects.create(project=project, lens=LENS, name="Talk to a human")
    billing = Topic.objects.create(project=project, lens=LENS, name="Billing questions")
    kept = Topic.objects.create(
        project=project, lens=LENS, name="Call back request", expected_handoff=True
    )
    for i in range(40):
        outcome = "escalated" if i < 26 else "resolved"
        unit(project, E1, human, outcome=outcome)
        unit(project, E2, billing, outcome=outcome)
    for _ in range(40):
        unit(project, E3, kept, outcome="resolved")

    marked = refit_module.mark_handoffs(project, LENS, timezone.now())

    assert marked == 1
    assert Topic.objects.get(id=human.id).expected_handoff is True
    assert Topic.objects.get(id=billing.id).expected_handoff is False
    # Never taken back.
    assert Topic.objects.get(id=kept.id).expected_handoff is True
