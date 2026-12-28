"""The re-sort after a person's change asks the model which sessions belong in
what changed (``ee.agenthub.topics.claim``); by vectors alone a topic described
in a person's own words took almost none of the sessions about it.

Everything but the models is real: ``run_resort`` on stored rows."""

from __future__ import annotations

from datetime import timedelta

import pytest
import structlog
from django.utils import timezone

from ee.agenthub.insights.llm import InsightModelError
from ee.agenthub.topics import choose, claim
from ee.agenthub.topics.tests.test_sort_by_model import Picker
from tfc.temporal.topics import resort
from tracer.models.topics import (
    TopicAssignment,
    TopicReviewItem,
    TopicTaxonomyVersion,
)
from tracer.services.topics import night, store
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

X, Y, Z = [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]
SEED = {"seed": {"vector": Y, "embed_model": "hash-v1"}}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    return settings


@pytest.fixture
def orders(observe_project):
    live(observe_project, embed_model="hash-v1")
    TopicTaxonomyVersion.objects.create(
        project=observe_project, lens="want", version=1, source="setup"
    )
    row = topic(observe_project, "Orders")
    rows = [{"topic_id": str(row.pk), "vector": X}]
    store.write_centroids(observe_project, "want", 1, rows, "hash-v1")
    return row


def sessions(project, count, want, vector, held=None, *, by="centroid", **fact):
    for n in range(count):
        row = store.upsert_fact(
            project,
            "sessions",
            f"{want}-{n:03d}",
            started_at=timezone.now() - timedelta(hours=2),
            lens_readings={"want": {"label": "", "answer": f"{want} {n}"}},
            embeddings={"want": vector},
            embed_model="hash-v1",
            **fact,
        )
        store.assign(
            project,
            "want",
            row,
            str(held.pk) if held else None,
            assigned_by=by,
            taxonomy_version=1,
        )


def held(project) -> dict:
    rows = store.assignments(project, "want").select_related("topic", "sub_topic")
    return {
        row.unit_id: (
            row.topic.name if row.topic else None,
            row.sub_topic.name if row.sub_topic else None,
        )
        for row in rows
    }


def added(project, name="Gift cards", **fields):
    return topic(project, name, origin="user", origin_ref=SEED, **fields)


def run(project, *topics):
    ids = [str(row.pk) for row in topics]
    return resort.run_resort(str(project.pk), "want", topic_ids=ids)


def test_an_added_topic_takes_what_is_about_it_however_near(
    observe_project, orders, monkeypatch
):
    # Nearer the topic they are in, yet about gift cards.
    sessions(observe_project, 5, "voucher", [0.8, 0.6, 0.0], orders)
    # Near the new topic, yet about something else.
    sessions(observe_project, 5, "parcel", [0.1, 0.9, 0.4], orders)
    sessions(observe_project, 5, "weather", [0.0, 0.7, 0.7])
    sessions(observe_project, 2, "voucher mine", Y, orders, by="human")
    cards = added(observe_project)
    picker = Picker({"voucher": "Gift cards", "parcel": "Orders", "weather": None})
    monkeypatch.setattr(choose, "chat_json", picker)

    assert run(observe_project, cards) == {"moved": 5}

    found = held(observe_project)
    assert found["voucher-003"] == ("Gift cards", None)
    assert found["parcel-001"] == ("Orders", None)
    assert found["weather-001"] == (None, None)
    # A person's own placement is not even asked about.
    assert found["voucher mine-000"] == ("Orders", None)
    assert not any("mine" in text for batch in picker.batches for text in batch)
    cards.refresh_from_db()
    assert cards.sort_progress["finished_at"] and "error" not in cards.sort_progress


def test_asking_stops_where_the_topic_ends(observe_project, orders, monkeypatch):
    monkeypatch.setattr(claim, "STEP", 10)
    sessions(observe_project, 10, "voucher", Y, orders)
    sessions(observe_project, 10, "parcel", [0.6, 0.8, 0.0], orders)
    sessions(observe_project, 30, "refund", [0.9, 0.4, 0.0], orders)
    picker = Picker({"voucher": "Gift cards", "parcel": "Orders"})
    monkeypatch.setattr(choose, "chat_json", picker)

    assert run(observe_project, added(observe_project)) == {"moved": 10}

    asked = [text for batch in picker.batches for text in batch]
    assert len(asked) == 20 and not any("refund" in text for text in asked)


def test_equal_answers_move_together_past_the_last_question(monkeypatch):
    """Two steps, or the last step and what lies past it, may hold sessions
    with one answer: it is asked once, and they all go where it says."""
    monkeypatch.setattr(claim, "STEP", 10)
    picker = Picker({"voucher": "Gift cards", "parcel": "Orders"})
    monkeypatch.setattr(choose, "chat_json", picker)
    choices = [choose.Choice("g", "Gift cards"), choose.Choice("o", "Orders")]

    def some(count, text, nearness):
        return [
            claim.Session(f"{text}-{n:02d}", text, frozenset({"g"}), nearness)
            for n in range(count)
        ]

    every = [*some(12, "voucher", 0.9), *some(28, "parcel", 0.5)]
    parents = {"g": None, "o": None}
    found = claim.claims("What users want", choices, parents, every)

    assert {found[f"voucher-{n:02d}"] for n in range(12)} == {"g"}
    assert {found[f"parcel-{n:02d}"] for n in range(28)} == {None}
    asked = [text for batch in picker.batches for text in batch]
    assert sorted(asked) == ["parcel", "voucher"]

    # The first step asks about one voucher in ten and is the last.
    monkeypatch.setattr(claim, "MIN_YIELD", 0.2)
    near = [*some(9, "parcel", 0.9), *some(5, "voucher", 0.8)]
    found = claim.claims("What users want", choices, parents, near)
    assert {found[f"voucher-{n:02d}"] for n in range(5)} == {"g"}


def test_what_a_removed_topic_held_is_asked_about_up_to_a_limit(monkeypatch):
    """Nearest first; the rest is left to the caller, who goes by vectors, and
    so is all that is left once the lens changed."""
    monkeypatch.setattr(claim, "STEP", 5)
    monkeypatch.setattr(claim, "MAX_ASKED", 10)
    picker = Picker({"parcel": "Orders", "weather": None})
    monkeypatch.setattr(choose, "chat_json", picker)
    every = [
        claim.Session(
            f"s{n:02d}",
            f"{'weather' if n == 3 else 'parcel'} {n}",
            frozenset({"o"}),
            1 - n / 100,
            may_stay=False,
        )
        for n in range(20)
    ]
    asked = ("What users want", [choose.Choice("o", "Orders")], {"o": None})

    found = claim.claims(*asked, every)

    assert found == {f"s{n:02d}": None if n == 3 else "o" for n in range(10)}
    assert [len(batch) for batch in picker.batches] == [5, 5]
    assert claim.claims(*asked, every, going=lambda: False) == {}
    going = iter([True, False]).__next__
    assert len(claim.claims(*asked, every, going=going)) == 5


def test_only_the_sessions_looked_at_are_read(observe_project, orders, monkeypatch):
    """A lens may hold far more sessions than one pass looks at."""
    monkeypatch.setattr(resort, "MAX_FACTS", 6)
    monkeypatch.setattr(resort, "BATCH", 4)
    sessions(observe_project, 30, "voucher", Y, orders)
    monkeypatch.setattr(choose, "chat_json", Picker({"voucher": "Gift cards"}))
    reads = []
    rows_of = store.assignments

    def read(project, lens, **narrowed):
        reads.append(narrowed)
        return rows_of(project, lens, **narrowed)

    cards = added(observe_project)
    monkeypatch.setattr(store, "assignments", read)
    assert run(observe_project, cards) == {"moved": 6}
    assert reads and all(len(read.get("unit_ids") or range(9)) <= 4 for read in reads)


def test_what_the_questions_cost_is_logged(observe_project, orders, monkeypatch):
    picker = Picker({"voucher": "Gift cards"})

    def priced(system, prompt, *, spend, **kwargs):
        spend.add(0.25)
        return picker(system, prompt)

    monkeypatch.setattr(choose, "chat_json", priced)
    sessions(observe_project, 3, "voucher", Y, orders)
    cards = added(observe_project)
    with structlog.testing.capture_logs() as logs:
        assert run(observe_project, cards) == {"moved": 3}
    (asked,) = [entry for entry in logs if entry["event"] == "topics_resort_asked"]
    assert (asked["sessions"], asked["cost_usd"]) == (3, 0.25)


def down(*args, **kwargs):
    raise InsightModelError("Down", unavailable=True)


def test_without_the_model_the_vectors_decide(observe_project, orders, monkeypatch):
    monkeypatch.setattr(choose, "chat_json", down)
    sessions(observe_project, 3, "voucher", Y, orders)
    sessions(observe_project, 3, "parcel", X, orders)

    assert run(observe_project, added(observe_project)) == {"moved": 3}

    found = held(observe_project)
    assert found["voucher-000"] == ("Gift cards", None)
    assert found["parcel-000"] == ("Orders", None)


def put_aside(project, goal, *words):
    """What a nightly run under way writes for the sessions in no topic that
    are about one of ``words``: they wait for its end to go to ``goal``."""
    topic_id, sub_id = night.place(project, "want", goal.pk)
    rows = TopicAssignment.no_workspace_objects.filter(project=project, topic=None)
    for word in words:
        rows.filter(unit_id__startswith=word).update(
            topic_id=topic_id, sub_topic_id=sub_id, distance=None
        )


def suggested(project, name, **fields):
    """A suggestion of an earlier night a person accepts now, as a topic."""
    item = TopicReviewItem.objects.create(
        project=project, lens="want", proposed_name=name, **fields
    )
    ref = {**SEED, "review_id": str(item.pk)}
    return item, topic(project, name, origin="review", origin_ref=ref)


@pytest.mark.parametrize("model_up", [True, False], ids=["asked", "by vectors"])
@pytest.mark.parametrize("by", ["added", "accepted"])
@pytest.mark.parametrize("goal", ["a topic there was", "a topic of the run"])
def test_a_new_topic_takes_what_a_nightly_run_under_way_put_aside(
    observe_project, orders, monkeypatch, goal, by, model_up
):
    """The sessions the run has sorted name no topic until it ends, only where
    they wait: a topic a person adds, or accepts, meanwhile takes those about
    it, and at the end the others go where the run had them go."""
    night.begin(observe_project)
    home = orders
    if goal == "a topic of the run":
        out_of_sight = {"status": "hidden", "origin_ref": dict(night.OUT_OF_SIGHT)}
        home = topic(observe_project, "Shipping", **out_of_sight)
    sessions(observe_project, 3, "voucher", Y)
    # Near enough to the new topic, but nearer to Orders.
    near = [0.8, 0.6, 0.0] if home is orders else Z
    sessions(observe_project, 3, "parcel", near)
    put_aside(observe_project, home, "voucher", "parcel")
    if by == "added":
        cards = added(observe_project)
    else:
        item, cards = suggested(observe_project, "Gift cards")
        sessions(observe_project, 2, "coupon", Y)
        marked = store.facts(observe_project).filter(unit_id__startswith="coupon")
        store.mark_suggestion(
            observe_project, "want", [fact.pk for fact in marked], item.pk
        )
    picks = {"voucher": "Gift cards", "coupon": "Gift cards", "parcel": home.name}
    monkeypatch.setattr(choose, "chat_json", Picker(picks) if model_up else down)

    run(observe_project, cards)

    new = {"voucher"} if by == "added" else {"voucher", "coupon"}

    def taken():
        return {
            unit.split("-")[0]
            for unit, place in held(observe_project).items()
            if place == ("Gift cards", None)
        }

    assert taken() == new
    if by == "added":
        # Undoing the add gives them back to the topic the run had them go to.
        cards.refresh_from_db()
        (noted,) = store.took_note(cards.origin_ref)["from"]
        assert (noted["topic"], len(noted["units"])) == (str(home.pk), 3)
    assert night.settle(observe_project)
    night.end(observe_project)
    assert taken() == new
    assert held(observe_project)["parcel-001"] == (home.name, None)


def test_an_accepted_suggestion_leaves_what_a_nightly_run_sorts_meanwhile(
    observe_project, orders, monkeypatch
):
    """The run makes a topic and puts sessions of the suggestion aside for it
    between the look for them and the write: they go on waiting. The others
    are in the new topic, and in no subtopic."""
    night.begin(observe_project)
    item, cards = suggested(observe_project, "Gift cards")
    sessions(observe_project, 2, "voucher", Y)
    sessions(observe_project, 2, "coupon", Y)
    marked = [fact.pk for fact in store.facts(observe_project)]
    store.mark_suggestion(observe_project, "want", marked, item.pk)
    # In no topic, with what is left of a place there was.
    rows = TopicAssignment.no_workspace_objects.filter(project=observe_project)
    late = topic(observe_project, "Late orders", parent=orders)
    rows.filter(unit_id="coupon-000").update(sub_topic=late)
    made, lock = [], store.lock_project

    def locking(project):
        lock(project)
        if not made:
            ref = dict(night.OUT_OF_SIGHT)
            made.append(topic(project, "Shipping", status="hidden", origin_ref=ref))
            put_aside(project, made[0], "voucher")

    monkeypatch.setattr(store, "lock_project", locking)
    now = timezone.now()
    window = (now - timedelta(days=30), now)

    moved = resort._claim_members(
        store, observe_project, "want", [cards], window, 1, now
    )

    assert moved == 2
    assert held(observe_project) == {
        "voucher-000": (None, "Shipping"),
        "voucher-001": (None, "Shipping"),
        "coupon-000": ("Gift cards", None),
        "coupon-001": ("Gift cards", None),
    }


@pytest.mark.parametrize("model_up", [True, False])
def test_a_removed_topics_sessions_go_to_a_topic_and_its_subtopic(
    observe_project, orders, monkeypatch, model_up
):
    """The nearest centroid is a subtopic's: the session goes into its topic
    and that subtopic, never into the subtopic as if it were a topic."""
    late = topic(observe_project, "Late orders", parent=orders)
    rows = [{"topic_id": str(late.pk), "vector": Z}]
    store.write_centroids(observe_project, "want", 1, rows, "hash-v1")
    gone = topic(
        observe_project, "Removed", status="hidden", origin_ref={"removed": True}
    )
    sessions(observe_project, 3, "slow parcel", Z, gone)
    picker = Picker({"slow": "Late orders"}) if model_up else Picker({}, refuses="slow")
    monkeypatch.setattr(choose, "chat_json", picker)

    assert run(observe_project) == {"moved": 3}

    assert set(held(observe_project).values()) == {("Orders", "Late orders")}


def test_a_split_topics_sessions_are_offered_its_parts_alone(
    observe_project, orders, monkeypatch
):
    late = topic(
        observe_project,
        "Late",
        origin="user",
        origin_ref={"split_from": str(orders.pk), "seed": SEED["seed"]},
    )
    lost = topic(
        observe_project,
        "Lost",
        origin="user",
        origin_ref={
            "split_from": str(orders.pk),
            "seed": {"vector": Z, "embed_model": "hash-v1"},
        },
    )
    other = topic(observe_project, "Refunds")
    rows = [{"topic_id": str(other.pk), "vector": X}]
    store.write_centroids(observe_project, "want", 1, rows, "hash-v1")
    orders.origin_ref = {"split_into": [str(late.pk), str(lost.pk)]}
    orders.save(update_fields=["origin_ref"])
    sessions(observe_project, 3, "lost parcel", X, orders)
    sessions(observe_project, 3, "refund", X, other)
    picker = Picker({"lost": "Lost"})
    monkeypatch.setattr(choose, "chat_json", picker)

    assert run(observe_project, late, lost) == {"moved": 3}

    assert held(observe_project)["lost parcel-001"] == ("Lost", None)
    assert held(observe_project)["refund-001"] == ("Refunds", None)
    (prompt,) = picker.prompts
    assert ": Refunds." not in prompt and ": Late." in prompt
