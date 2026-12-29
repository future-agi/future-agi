"""Sorting a lens again after a person's change (tfc.temporal.topics.resort).

``run_resort`` keeps every topic's centroid but those of removed and split
topics, seeds the topics a change asked to sort (from the sessions they were
made from, a review item's centroid…), and moves only the sessions the change
asks to move under the lens's current version, never a person's own
placement: a sorted topic takes the ones nearer it than their own topic, a
split topic gives its own to its parts. A change that lands mid-pass makes
another pass, up to three.

The store, the nearest-centroid search and the embedding thresholds are
stubbed; topics, centroids and review items are real rows.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from django.utils import timezone
from temporalio.exceptions import ApplicationError

from tfc.temporal.topics import resort
from tracer.models.topics import (
    TopicCentroid,
    TopicReviewItem,
    TopicStatus,
    TopicTaxonomyVersion,
)
from tracer.services.topics import analytics, store
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
X, Y, Z = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]
SORTING = {
    "done": 0,
    "total": 0,
    "started_at": "2026-12-09T11:00:00+00:00",
    "finished_at": None,
}


class World:
    """The lens's facts and assignments, and a nearest-centroid search."""

    def __init__(self, monkeypatch, project):
        self.project = project
        self.facts: list[SimpleNamespace] = []
        self.current: dict[str, dict] = {}
        self.assigned: list[tuple] = []
        monkeypatch.setattr(store, "active_centroids", self.active_centroids)
        monkeypatch.setattr(store, "facts", self.facts_of)
        monkeypatch.setattr(store, "assignments", self.assignments)
        monkeypatch.setattr(store, "assign", self.assign)
        nearest = SimpleNamespace(nearest=self.nearest)
        embed = SimpleNamespace(ASSIGN_MIN_SIM={"*": 0.55})
        monkeypatch.setattr(resort, "_ee_modules", lambda: (nearest, embed))

    def fact(
        self, unit_id, vector, *, model="m1", topic_id=None, by="centroid", version=1
    ):
        self.facts.append(
            SimpleNamespace(
                unit_id=unit_id,
                embeddings={"want": list(vector)},
                embed_model=model,
                started_at=NOW - timedelta(days=1),
            )
        )
        self.current[unit_id] = {
            "topic_id": str(topic_id) if topic_id else None,
            "assigned_by": by,
            "taxonomy_version": version,
        }

    def active_centroids(self, project, lens):
        rows = list(
            TopicCentroid.objects.filter(project=project, lens=lens, taxonomy_version=1)
        )
        return 1, rows

    def facts_of(self, project, *, unit=None, window=None, unit_ids=None):
        if unit_ids is None:
            return list(self.facts)
        return [fact for fact in self.facts if fact.unit_id in unit_ids]

    def assignments(
        self,
        project,
        lens,
        *,
        window=None,
        topic_ids=None,
        unit_ids=None,
        include_other=True,
    ):
        return [
            SimpleNamespace(unit_id=unit_id, sub_topic_id=None, **row)
            for unit_id, row in self.current.items()
            if unit_ids is None or unit_id in unit_ids
        ]

    def assign(
        self,
        project,
        lens,
        fact,
        topic_id,
        *,
        sub_topic_id=None,
        distance=None,
        assigned_by,
        taxonomy_version,
    ):
        held = self.current.get(fact.unit_id)
        if held and held["assigned_by"] == "human" and assigned_by != "human":
            return None
        self.assigned.append((fact.unit_id, topic_id, assigned_by, taxonomy_version))
        self.current[fact.unit_id] = {
            "topic_id": topic_id,
            "assigned_by": assigned_by,
            "taxonomy_version": taxonomy_version,
        }
        return SimpleNamespace(unit_id=fact.unit_id, topic_id=topic_id)

    @staticmethod
    def nearest(vectors, centroids, min_sim):
        matrix = np.asarray([row.vector for row in centroids], dtype=float)
        matrix = matrix / np.linalg.norm(matrix, axis=1, keepdims=True)
        found = []
        for vector in np.asarray(vectors, dtype=float):
            sims = matrix @ vector
            best = int(np.argmax(sims))
            topic_id = str(centroids[best].topic_id) if sims[best] >= min_sim else None
            found.append((topic_id, 1 - float(sims[best])))
        return found


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    # Topics bills and is licensed as part of Insights (CONTRACT Q2).
    switch_on(settings, monkeypatch, "insights", "turing_models")
    return settings


@pytest.fixture
def config(observe_project):
    return live(observe_project, embed_model="m1")


@pytest.fixture
def world(monkeypatch, observe_project, config):
    for version, source in ((1, "setup"), (2, "human")):
        TopicTaxonomyVersion.objects.create(
            project=observe_project, lens="want", version=version, source=source
        )
    return World(monkeypatch, observe_project)


def centroid(project, topic_row, vector, version=1, model="m1"):
    return TopicCentroid.objects.create(
        project=project,
        lens="want",
        taxonomy_version=version,
        topic=topic_row,
        vector=list(vector),
        member_count=0,
        embed_model=model,
        frozen_at=timezone.now(),
    )


def run(project, topic_ids=()):
    return resort.run_resort(
        str(project.id),
        "want",
        topic_ids=[str(i) for i in topic_ids],
        edit_id="e1",
        now=NOW,
    )


# ─── run_resort ──────────────────────────────────────────────────────────────
def test_a_new_topic_takes_the_units_nearest_its_seed(observe_project, world):
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    price = topic(
        observe_project,
        "Price match",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"seed": {"unit_ids": ["u3"]}},
        sort_progress=SORTING,
    )
    world.fact("u1", X, topic_id=orders.id)
    world.fact("u2", [0.1, 1.0, 0.0])
    world.fact("u3", Y)
    # Embedded with another model: never compared.
    world.fact("u4", Y, model="m2")

    result = run(observe_project, [price.id])

    assert result == {"moved": 2}
    assert ("u2", str(price.id), "centroid", 2) in world.assigned
    assert ("u3", str(price.id), "centroid", 2) in world.assigned
    # Unchanged, but written under the current version.
    assert ("u1", str(orders.id), "centroid", 2) in world.assigned
    assert all(unit_id != "u4" for unit_id, *_ in world.assigned)
    rows = {
        str(row.topic_id): row
        for row in TopicCentroid.objects.filter(
            project=observe_project, taxonomy_version=2
        )
    }
    assert set(rows) == {str(orders.id), str(price.id)}
    assert np.allclose(rows[str(price.id)].vector, Y)
    assert rows[str(price.id)].member_count == 2
    price.refresh_from_db()
    assert price.status == TopicStatus.ACTIVE
    assert price.sort_progress["finished_at"]
    assert price.sort_progress["done"] == price.sort_progress["total"] == 4


def test_resort_stops_when_the_credit_check_is_unavailable(
    observe_project, world, monkeypatch
):
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    price = topic(
        observe_project,
        "Price match",
        origin_ref={"seed": {"unit_ids": ["u3"]}},
        sort_progress=SORTING,
    )
    world.fact("u3", Y)
    world.facts[-1].said = {"label": "Price match", "answer": "Asks for a price match"}
    world.facts[-1].failure_present = False

    from ee.agenthub.topics import billing, claim

    cap_checks = []

    def unavailable(*args, **kwargs):
        cap_checks.append((args, kwargs))
        raise billing.CreditCheckUnavailable("billing is unavailable")

    def unexpected_call(*args, **kwargs):
        pytest.fail(
            "model claims and billing must not run when credit check is unavailable"
        )

    monkeypatch.setattr(billing, "cap_reached", unavailable)
    monkeypatch.setattr(claim, "claims", unexpected_call)
    monkeypatch.setattr(billing, "charge_units", unexpected_call)

    assert run(observe_project, [price.id]) == {"moved": 1}
    assert cap_checks
    assert ("u3", str(price.id), "centroid", 2) in world.assigned
    price.refresh_from_db()
    assert price.sort_progress["finished_at"]


def test_a_persons_placement_is_left_alone(observe_project, world):
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    price = topic(
        observe_project,
        "Price match",
        origin_ref={"seed": {"unit_ids": ["u3"]}},
        sort_progress=SORTING,
    )
    world.fact("u2", Y, by="human")
    world.fact("u3", Y)

    run(observe_project, [price.id])

    assert all(unit_id != "u2" for unit_id, *_ in world.assigned)
    assert world.current["u2"]["assigned_by"] == "human"
    assert world.current["u3"]["topic_id"] == str(price.id)


def test_removed_and_split_topics_lose_their_centroids(observe_project, world):
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    removed = topic(
        observe_project,
        "Removed",
        status=TopicStatus.HIDDEN,
        origin_ref={"removed": True},
    )
    centroid(observe_project, removed, Z)
    split = topic(
        observe_project,
        "Split",
        status=TopicStatus.HIDDEN,
        origin_ref={"split_into": ["x"]},
    )
    centroid(observe_project, split, Y)
    hidden = topic(observe_project, "Hidden", status=TopicStatus.HIDDEN)
    centroid(observe_project, hidden, [0.0, 0.7, 0.7])
    world.fact("u5", Z, topic_id=removed.id)
    world.fact("u6", Y, topic_id=split.id)

    run(observe_project, [removed.id])

    kept = {
        str(topic_id)
        for topic_id in TopicCentroid.objects.filter(
            project=observe_project, taxonomy_version=2
        ).values_list("topic_id", flat=True)
    }
    # A hidden topic keeps its centroid; removed and split ones don't.
    assert kept == {str(orders.id), str(hidden.id)}
    # A removed topic's session goes to the nearest kept topic.
    assert world.current["u5"]["topic_id"] == str(hidden.id)
    # A split topic's sessions go only to its parts: near none (it has none
    # here), one stays with it and reads as Other.
    assert world.current["u6"]["topic_id"] == str(split.id)


def test_an_accepted_review_topic_is_seeded_from_its_item(observe_project, world):
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="Coupons",
        centroid=list(Z),
        embed_model="m1",
    )
    coupons = topic(
        observe_project,
        "Coupons",
        origin="review",
        origin_ref={"review_id": str(item.id)},
    )
    world.fact("u7", Z)

    run(observe_project)

    assert world.current["u7"]["topic_id"] == str(coupons.id)
    coupons.refresh_from_db()
    assert coupons.sort_progress["finished_at"]
    assert coupons.status == TopicStatus.ACTIVE


def test_a_topic_with_no_comparable_seed_finishes_with_the_reason(
    observe_project, world, monkeypatch
):
    """Words alone can't be compared with this lens's sessions: the topic
    finishes at once, with the reason, rather than reading "Sorting" for
    good, and takes nothing."""
    from tracer.services.topics import add_preview

    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    monkeypatch.setattr(
        add_preview,
        "lens_sample",
        lambda *args, **kwargs: add_preview.Sample(embed_model="hash-v1"),
    )
    named = topic(observe_project, "Only words", sort_progress=SORTING)
    world.fact("u1", X)

    run(observe_project, [named.id])

    named.refresh_from_db()
    assert named.sort_progress["error"] == "no_seed"
    assert named.sort_progress["finished_at"]
    assert world.current["u1"]["topic_id"] is None


def test_a_topic_the_pipeline_found_is_never_sorted_unasked(
    observe_project, world, monkeypatch
):
    """A lens with no centroids (the demo's): adding a topic sorts that one
    topic. The topics the pipeline found are never marked sorting, even when
    their words could seed them, and keep every session the new topic is not
    closer to."""
    orders = topic(observe_project, "Orders")
    refunds = topic(observe_project, "Refunds")
    monkeypatch.setattr(resort._Seeds, "_text", lambda self, row: np.asarray(X))
    price = topic(
        observe_project,
        "Price match",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"seed": {"unit_ids": ["p1"]}},
        sort_progress=SORTING,
    )
    world.fact("o1", X, topic_id=orders.id)
    world.fact("r1", Z, topic_id=refunds.id)
    world.fact("p1", Y, topic_id=refunds.id)

    assert run(observe_project, [price.id]) == {"moved": 1}

    assert world.current["o1"]["topic_id"] == str(orders.id)
    assert world.current["r1"]["topic_id"] == str(refunds.id)
    assert world.current["p1"]["topic_id"] == str(price.id)
    for row in (orders, refunds):
        row.refresh_from_db()
        assert row.sort_progress == {}
    kept = TopicCentroid.objects.filter(project=observe_project, taxonomy_version=2)
    assert set(kept.values_list("topic_id", flat=True)) == {price.id}


def test_a_split_of_a_topic_with_a_centroid_gives_only_its_own_sessions(
    observe_project, world
):
    """A lens with centroids: the split topic's sessions go only to its
    parts, and no other topic's session moves, however near a part it is."""
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, [1.0, 0.2, 0.0])
    source = topic(observe_project, "Refunds", sort_progress=SORTING)
    centroid(observe_project, source, [0.0, 0.7, 0.7])
    late = topic(
        observe_project,
        "Late",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"split_from": str(source.id), "seed": {"unit_ids": ["r1"]}},
        sort_progress=SORTING,
    )
    lost = topic(
        observe_project,
        "Lost",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"split_from": str(source.id), "seed": {"unit_ids": ["r2"]}},
        sort_progress=SORTING,
    )
    source.origin_ref = {"split_into": [str(late.id), str(lost.id)]}
    source.save(update_fields=["origin_ref"])
    world.fact("o1", X, topic_id=orders.id)
    # Nearer Late than Orders, but Orders' own.
    world.fact("o2", [0.3, 1.0, 0.0], topic_id=orders.id)
    world.fact("r1", Y, topic_id=source.id)
    world.fact("r2", Z, topic_id=source.id)
    world.fact("r3", [-1.0, 0.0, 0.0], topic_id=source.id)
    world.fact("n1", Y)

    assert run(observe_project, [late.id, lost.id, source.id]) == {"moved": 2}

    assert world.current["o1"]["topic_id"] == str(orders.id)
    assert world.current["o2"]["topic_id"] == str(orders.id)
    assert world.current["r1"]["topic_id"] == str(late.id)
    assert world.current["r2"]["topic_id"] == str(lost.id)
    assert world.current["r3"]["topic_id"] == str(source.id)
    # Nor does a part take a session from Other.
    assert world.current["n1"]["topic_id"] is None
    orders.refresh_from_db()
    assert orders.sort_progress == {}
    source.refresh_from_db()
    assert source.status == TopicStatus.HIDDEN


def test_a_split_moves_only_its_own_sessions_and_hides_the_source_when_done(
    observe_project, world, monkeypatch
):
    """A lens whose topics have no centroids (sorted before centroids were
    kept): a split moves the source's sessions into its parts, leaves every
    other topic's sessions where they are (even ones right next to a part)
    and never marks those topics sorting, keeps a source session near no
    part with the source, then hides the source once both parts finish."""
    from tracer.services.topics import add_preview

    monkeypatch.setattr(
        add_preview,
        "lens_sample",
        lambda *args, **kwargs: add_preview.Sample(embed_model="hash-v1"),
    )
    orders = topic(observe_project, "Orders")
    source = topic(observe_project, "Refunds", sort_progress=SORTING)
    late = topic(
        observe_project,
        "Late",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"split_from": str(source.id), "seed": {"unit_ids": ["r1"]}},
        sort_progress=SORTING,
    )
    lost = topic(
        observe_project,
        "Lost",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"split_from": str(source.id), "seed": {"unit_ids": ["r2"]}},
        sort_progress=SORTING,
    )
    source.origin_ref = {"split_into": [str(late.id), str(lost.id)]}
    source.save(update_fields=["origin_ref"])
    world.fact("o1", X, topic_id=orders.id)
    world.fact("o2", Y, topic_id=orders.id)
    world.fact("r1", Y, topic_id=source.id)
    world.fact("r2", Z, topic_id=source.id)
    world.fact("r3", X, topic_id=source.id)

    result = run(observe_project, [late.id, lost.id, source.id])

    assert result == {"moved": 2}
    assert world.current["o1"]["topic_id"] == str(orders.id)
    # Right next to Late, but another topic's: a part takes only its own.
    assert world.current["o2"]["topic_id"] == str(orders.id)
    assert world.current["r1"]["topic_id"] == str(late.id)
    assert world.current["r2"]["topic_id"] == str(lost.id)
    # Near no part: it stays with the source (Other once it is hidden), so
    # an undo finds it there.
    assert world.current["r3"]["topic_id"] == str(source.id)
    orders.refresh_from_db()
    assert orders.sort_progress == {}
    for part in (late, lost):
        part.refresh_from_db()
        assert part.sort_progress["finished_at"]
        assert part.status == TopicStatus.ACTIVE
    source.refresh_from_db()
    assert source.status == TopicStatus.HIDDEN
    assert source.sort_progress["finished_at"]


def test_a_splits_progress_counts_the_split_topics_units_only(
    observe_project, world, monkeypatch
):
    """A split moves only the units its topic holds, so its parts' progress
    counts those (3 here), not every unit of the lens the pass reads (5)."""
    from tracer.services.topics import add_preview

    monkeypatch.setattr(
        add_preview,
        "lens_sample",
        lambda *args, **kwargs: add_preview.Sample(embed_model="hash-v1"),
    )
    every = world.assignments

    def held_by(project, lens, *, topic_ids=None, **kwargs):
        rows = every(project, lens, **kwargs)
        if topic_ids is None:
            return rows
        return [row for row in rows if row.topic_id in set(topic_ids)]

    monkeypatch.setattr(store, "assignments", held_by)
    orders = topic(observe_project, "Orders")
    source = topic(observe_project, "Refunds", sort_progress=SORTING)
    late = topic(
        observe_project,
        "Late",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"split_from": str(source.id), "seed": {"unit_ids": ["r1"]}},
        sort_progress=SORTING,
    )
    source.origin_ref = {"split_into": [str(late.id)]}
    source.save(update_fields=["origin_ref"])
    world.fact("o1", X, topic_id=orders.id)
    world.fact("o2", Y, topic_id=orders.id)
    world.fact("r1", Y, topic_id=source.id)
    world.fact("r2", Z, topic_id=source.id)
    world.fact("r3", X, topic_id=source.id)
    writes = []
    set_progress = resort._set_progress

    def record(topic_row, progress):
        writes.append((str(topic_row.id), dict(progress)))
        set_progress(topic_row, progress)

    monkeypatch.setattr(resort, "_set_progress", record)

    run(observe_project, [late.id, source.id])

    late.refresh_from_db()
    assert late.sort_progress["finished_at"]
    assert (late.sort_progress["done"], late.sort_progress["total"]) == (3, 3)
    # From the first write on, never the whole lens (5).
    first = next(p for key, p in writes if key == str(late.id))
    assert first["total"] == 3


def test_a_source_stays_shown_when_a_part_could_not_sort(
    observe_project, world, monkeypatch
):
    from tracer.services.topics import add_preview

    monkeypatch.setattr(
        add_preview,
        "lens_sample",
        lambda *args, **kwargs: add_preview.Sample(embed_model="hash-v1"),
    )
    source = topic(observe_project, "Refunds", sort_progress=SORTING)
    # A part nothing can seed finishes with the reason; the source stays on
    # the list, no longer sorting, with its sessions.
    words = topic(observe_project, "Only words", sort_progress=SORTING)
    source.origin_ref = {"split_into": [str(words.id)]}
    source.save(update_fields=["origin_ref"])
    world.fact("r1", Y, topic_id=source.id)

    run(observe_project, [words.id, source.id])

    source.refresh_from_db()
    assert source.status == TopicStatus.ACTIVE
    assert source.sort_progress["finished_at"]
    assert source.sort_progress["error"] == "split_incomplete"
    assert world.current["r1"]["topic_id"] == str(source.id)


def test_a_source_stays_sorting_while_a_part_still_sorts(
    observe_project, config, world
):
    """A pass that finds the lens changed under it stops (unless it is the
    last); its topics stay sorting, so the source waits on its parts."""
    source = topic(observe_project, "Refunds", sort_progress=SORTING)
    late = topic(
        observe_project,
        "Late",
        origin="user",
        origin_ref={"split_from": str(source.id), "seed": {"unit_ids": ["r1"]}},
        sort_progress=SORTING,
    )
    source.origin_ref = {"split_into": [str(late.id)]}
    source.save(update_fields=["origin_ref"])
    world.fact("r1", Y, topic_id=source.id)
    TopicTaxonomyVersion.objects.create(
        project=observe_project, lens="want", version=3, source="human"
    )

    moved = resort._one_pass(
        store,
        *resort._ee_modules(),
        observe_project,
        config,
        "want",
        {str(late.id)},
        2,
        NOW,
        final=False,
    )

    assert moved == 0
    assert world.current["r1"]["topic_id"] == str(source.id)
    late.refresh_from_db()
    source.refresh_from_db()
    assert late.sort_progress["finished_at"] is None
    assert source.status == TopicStatus.ACTIVE
    assert source.sort_progress["finished_at"] is None


def test_a_topic_an_earlier_pass_left_sorting_is_finished(
    observe_project, world, monkeypatch
):
    """QA's lens: every topic read "Sorting 30 days · 0%" for good, because
    an earlier pass marked each centroid-less topic sorting and could not
    seed it. A later pass of another change finishes those, with the reason,
    and leaves their sessions where they are."""
    from tracer.services.topics import add_preview

    monkeypatch.setattr(
        add_preview,
        "lens_sample",
        lambda *args, **kwargs: add_preview.Sample(embed_model="hash-v1"),
    )
    orders = topic(observe_project, "Orders", sort_progress=SORTING)
    added = topic(
        observe_project,
        "Price match",
        status=TopicStatus.CANDIDATE,
        origin="user",
        origin_ref={"seed": {"unit_ids": ["u3"]}},
        sort_progress=SORTING,
    )
    world.fact("o1", X, topic_id=orders.id)
    world.fact("u3", Y)

    run(observe_project, [added.id])

    orders.refresh_from_db()
    assert orders.sort_progress["finished_at"]
    assert orders.sort_progress["error"] == "no_seed"
    assert world.current["o1"]["topic_id"] == str(orders.id)
    added.refresh_from_db()
    assert added.sort_progress["finished_at"]
    assert "error" not in added.sort_progress


def test_a_failed_pass_leaves_no_topic_sorting(observe_project, world, monkeypatch):
    orders = topic(observe_project, "Orders")
    centroid(observe_project, orders, X)
    price = topic(
        observe_project,
        "Price match",
        origin_ref={"seed": {"unit_ids": ["u3"]}},
        sort_progress=SORTING,
    )
    world.fact("u3", Y)

    def broken(*args, **kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(store, "assignments", broken)

    with pytest.raises(RuntimeError):
        run(observe_project, [price.id])

    price.refresh_from_db()
    assert price.sort_progress["error"] == "failed"
    assert price.sort_progress["finished_at"]


def test_an_edit_mid_pass_makes_another_pass(observe_project, config, monkeypatch):
    passes = []
    finals = []
    monkeypatch.setattr(resort, "_ee_modules", lambda: (None, None))

    def one_pass(
        store_, assign, embed, project, config_, lens, requested, version, now, final
    ):
        passes.append(version)
        finals.append(final)
        return 1

    monkeypatch.setattr(resort, "_one_pass", one_pass)
    versions = iter([2, 3, 3, 3, 3])
    monkeypatch.setattr(
        resort, "_current_version", lambda project, lens: next(versions)
    )

    assert run(observe_project) == {"moved": 2}
    assert passes == [2, 3]
    assert finals == [False, False]

    passes.clear()
    finals.clear()
    rising = iter(range(10, 20))
    monkeypatch.setattr(resort, "_current_version", lambda project, lens: next(rising))
    assert run(observe_project) == {"moved": resort.MAX_PASSES}
    assert len(passes) == resort.MAX_PASSES == 3
    # Only the last pass runs to the end whatever lands.
    assert finals == [False, False, True]


def test_sessions_moved_after_the_sorting_drop_the_kept_reads(
    observe_project, config, monkeypatch
):
    """Sessions sent back once the topics' progress is written touch no topic
    and no edit: the re-sort says so, and the reads kept until then are not
    found again. One that moved none keeps them."""
    returned = iter([0, 3])
    monkeypatch.setattr(resort, "_ee_modules", lambda: (None, None))
    monkeypatch.setattr(resort, "_absorb_merged", lambda *args: 0)
    monkeypatch.setattr(resort, "_one_pass", lambda *args, **kwargs: 0)
    monkeypatch.setattr(resort, "_return_stranded", lambda *args: next(returned))
    before = analytics.lens_stamp(observe_project, "want")
    assert run(observe_project) == {"moved": 0}
    assert analytics.lens_stamp(observe_project, "want") == before
    assert run(observe_project) == {"moved": 3}
    assert analytics.lens_stamp(observe_project, "want") != before


# ─── The activity's gates ────────────────────────────────────────────────────
def _input(project):
    return {
        "project_id": str(project.id),
        "lens": "want",
        "topic_ids": [],
        "edit_id": None,
    }


def test_a_denied_licence_fails_for_good(observe_project, config):
    enterprise()
    with pytest.raises(ApplicationError) as raised:
        resort.run_resort_input(_input(observe_project))
    assert raised.value.non_retryable is True
    assert raised.value.type == "CapabilityDenied"


def test_an_entitlement_outage_is_retried(observe_project, config, monkeypatch):
    from tfc import ee_gating

    def unavailable(feature, org_id=None, **kwargs):
        raise ee_gating.FeatureUnavailable(
            feature, detail="The entitlement service is unavailable."
        )

    monkeypatch.setattr(ee_gating, "check_ee_feature", unavailable)
    with pytest.raises(ApplicationError) as raised:
        resort.run_resort_input(_input(observe_project))
    assert raised.value.non_retryable is False
    assert raised.value.type == "CapabilityUnavailable"


def test_nothing_is_sorted_while_topics_is_switched_off(
    observe_project, config, topics_on, monkeypatch
):
    topics_on.TOPICS_TAB = False
    monkeypatch.setattr(resort, "run_resort", lambda *a, **k: pytest.fail("ran"))
    assert resort.run_resort_input(_input(observe_project)) == {"moved": 0}


def test_nothing_is_sorted_unless_topics_is_live(observe_project, config, monkeypatch):
    config.status = "off"
    config.save(update_fields=["status"])
    monkeypatch.setattr(resort, "run_resort", lambda *a, **k: pytest.fail("ran"))
    assert resort.run_resort_input(_input(observe_project)) == {"moved": 0}


# ─── Workflow and activity ───────────────────────────────────────────────────
def test_the_workflow_runs_the_activity_with_its_input(monkeypatch):
    calls = []

    async def execute_activity(name, payload, **options):
        calls.append((name, payload, options))
        return {"moved": 3}

    monkeypatch.setattr(resort.workflow, "execute_activity", execute_activity)
    request = {
        "project_id": "p1",
        "organization_id": "o1",
        "lens": "want",
        "topic_ids": ["t1"],
        "edit_id": "e1",
    }

    result = asyncio.run(resort.TopicResortWorkflow().run(request))

    assert result == {"moved": 3}
    ((name, payload, options),) = calls
    assert name == "topics_resort_lens"
    assert payload == {
        "project_id": "p1",
        "lens": "want",
        "topic_ids": ["t1"],
        "edit_id": "e1",
    }
    assert options["start_to_close_timeout"] == timedelta(minutes=60)
    assert options["heartbeat_timeout"] == timedelta(minutes=2)
    assert options["retry_policy"].maximum_attempts == 3


def test_the_activity_runs_the_resort_in_a_thread(monkeypatch):
    seen = []
    monkeypatch.setattr(
        resort, "run_resort_input", lambda payload: seen.append(payload) or {"moved": 1}
    )
    payload = {"project_id": "p1", "lens": "want", "topic_ids": [], "edit_id": None}
    assert asyncio.run(resort.topics_resort_lens(payload)) == {"moved": 1}
    assert seen == [payload]
