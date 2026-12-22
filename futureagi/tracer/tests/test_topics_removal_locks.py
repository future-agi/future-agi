"""Removing a unit from Topics while something else writes there.

A removal (a source delete, retention, an erasure) and the writers that place
units (sorting, a person's move, a review decision, a drain's batch) run at
the same time. Whichever comes second waits for the first on a row it takes
before it changes anything, so nothing is left placed for a removed unit, and
neither ever holds what the other is waiting for.

The two sides run on their own connections; ``pg_blocking_pids`` shows the
second one waiting (``blocked_query``), rather than a sleep.
"""

from __future__ import annotations

import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest
from django.db import connection, transaction
from django.utils import timezone
from rest_framework import status

from tfc.temporal.topics import resort
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicReviewItem,
    TopicSessionFact,
    TopicTaxonomyVersion,
)
from tracer.services.topics import erasure, store
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_source_deletion_fence import blocked_query, worker

pytestmark = pytest.mark.django_db(transaction=True)

LENS = "want"
VECTOR = [1.0, 0.0]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    # Without the starters module a decision starts no sorting.
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", None)
    return settings


@contextmanager
def first(change):
    """``change`` made here and not committed yet, for as long as the block
    runs; a lock this side can't have within 2 seconds fails the test."""
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '2s'")
        yield change()


def second(pool, operation):
    """``operation`` started on a connection of its own: its future, and the
    process it runs in."""
    ready, pid = Event(), []
    future = pool.submit(worker, operation, ready, pid)
    assert ready.wait(5)
    return future, pid[0]


def _hold_project(project):
    """As a source delete takes the project before anything it removes."""
    rows = Project._base_manager.select_for_update(no_key=True)
    return rows.get(pk=project.pk)


def _fact(project, unit_id, **fields):
    return store.upsert_fact(project, "sessions", unit_id, **fields)


def _place(project, fact, topic_id=None):
    return store.assign(
        project, LENS, fact, topic_id, assigned_by="centroid", taxonomy_version=1
    )


def _placed(project) -> list[str]:
    return sorted(
        store.assignments(project, LENS, include_other=True).values_list(
            "unit_id", flat=True
        )
    )


def _table(model) -> str:
    return model._meta.db_table


# ─── Placing against removing ────────────────────────────────────────────────
def test_a_removal_waits_for_a_unit_being_placed_and_removes_it_too(observe_project):
    fact = _fact(observe_project, "s1")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _place(observe_project, fact)):
            removed, pid = second(
                pool,
                lambda: store.tombstone_units(str(observe_project.id), ["s1"]),
            )
            assert _table(TopicSessionFact) in blocked_query(pid)
        assert removed.result(timeout=5) == 1

    assert _placed(observe_project) == []


@pytest.mark.parametrize(
    "remove", [store.tombstone_units, store.erase_units], ids=["tombstoned", "erased"]
)
def test_a_unit_being_removed_is_waited_for_and_not_placed(observe_project, remove):
    fact = _fact(observe_project, "s1")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: remove(str(observe_project.id), ["s1"])):
            placed, pid = second(pool, lambda: _place(observe_project, fact))
            assert _table(TopicSessionFact) in blocked_query(pid)
        assert placed.result(timeout=5) is None

    assert _placed(observe_project) == []


def test_an_erasure_waits_for_a_batch_being_stored_and_erases_it(observe_project):
    """A drain holds the project, then writes facts: an erasure takes the
    project first too, so the batch can still write and is erased with the
    rest."""
    config = live(observe_project)
    _fact(observe_project, "s1")
    observe_project.refresh_from_db()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: store.lock_for_write(observe_project, config)):
            erased, pid = second(
                pool,
                lambda: erasure.erase_for_request(str(observe_project.id), ["s1"]),
            )
            assert _table(Project) in blocked_query(pid)
            _place(observe_project, _fact(observe_project, "s1", summary="Again"))
        assert erased.result(timeout=5) == 1

    assert not TopicSessionFact._base_manager.exists()
    assert not TopicAssignment._base_manager.exists()


# ─── Locks taken in the same order ───────────────────────────────────────────
def test_a_review_decision_waits_for_a_removal_that_needs_its_item(
    auth_client, observe_project
):
    """The removal holds the project and then drops a quote from the item the
    decision is about: the decision must not hold the item meanwhile. Once it
    goes on, the topic it makes copies only the quotes left."""
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens=LENS,
        proposed_name="Late refunds",
        quotes=[
            {"quote": "Where is my money?", "session_id": "s1"},
            {"quote": "It never arrived", "session_id": "s2"},
        ],
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            decided, pid = second(
                pool,
                lambda: auth_client.post(
                    f"/tracer/topics/review/{item.id}/",
                    {"action": "accept"},
                    format="json",
                ),
            )
            assert _table(Project) in blocked_query(pid)
            assert erasure.scrub_quotes(observe_project.id, ["s1"]) == 1
        response = decided.result(timeout=10)

    assert response.status_code == status.HTTP_200_OK, response.content
    made = Topic.objects.get(id=response.json()["result"]["topic_id"])
    assert made.examples == ["It never arrived"]


def _rename(client, project, row):
    response = client.post(
        "/tracer/topics/edits/",
        {
            "project_id": str(project.id),
            "lens": LENS,
            "op": "rename",
            "topic_ids": [str(row.id)],
            "name": "Refund status",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content


def _sort_into(client, project, row):
    resort.run_resort(str(project.id), LENS, topic_ids=[str(row.id)])


def _sortable(project, monkeypatch, **fields) -> Topic:
    """A lens of one added topic, near every unit: a re-sort of it takes them
    all."""
    monkeypatch.setattr(
        resort,
        "_ee_modules",
        lambda: (
            SimpleNamespace(
                nearest=lambda vectors, centroids, _: [
                    (str(centroids[0].topic_id), 0.0) for _ in vectors
                ]
            ),
            SimpleNamespace(ASSIGN_MIN_SIM={"*": 0.5}),
        ),
    )
    live(project, embed_model="m1")
    TopicTaxonomyVersion.objects.create(project=project, lens=LENS, version=1)
    added = topic(project, "Refunds", origin="user", **fields)
    TopicCentroid.objects.create(
        project=project,
        lens=LENS,
        taxonomy_version=1,
        topic=added,
        vector=VECTOR,
        embed_model="m1",
        frozen_at=timezone.now(),
    )
    return added


def _read(project, unit_id) -> TopicSessionFact:
    """A unit read in the lens, with its vector."""
    return _fact(
        project,
        unit_id,
        lens_readings={LENS: {"answer": "A refund", "label": ""}},
        embeddings={LENS: VECTOR},
        embed_model="m1",
    )


@pytest.mark.parametrize("change", [_rename, _sort_into], ids=["edit", "re-sort"])
def test_a_change_to_topics_waits_for_a_removal_that_needs_them(
    auth_client, observe_project, monkeypatch, change
):
    """The removal holds the project, then takes the unit's place and drops
    its words from the topic: a change must not hold the topic meanwhile."""
    refunds = _sortable(
        observe_project,
        monkeypatch,
        root_cause={"text": "t", "evidence": [{"quote": "q", "unit_id": "s1"}]},
    )
    for unit_id in ("s1", "s2"):
        _place(observe_project, _read(observe_project, unit_id), str(refunds.id))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            changed, pid = second(
                pool, lambda: change(auth_client, observe_project, refunds)
            )
            assert _table(Project) in blocked_query(pid)
            assert store.tombstone_units(str(observe_project.id), ["s1"]) == 1
            assert erasure.scrub_quotes(observe_project.id, ["s1"]) == 1
        changed.result(timeout=10)

    assert _placed(observe_project) == ["s2"]
    refunds.refresh_from_db()
    assert refunds.root_cause["evidence"] == []


def test_a_suggestion_of_units_being_sorted_waits_for_the_whole_batch(
    observe_project, monkeypatch
):
    """The nightly run notes a suggestion on units a re-sort is placing. The
    batch takes them one at a time, newest first, and the note takes them all
    in another order: it must hold none of them while it waits."""
    added = _sortable(observe_project, monkeypatch)
    facts = [_read(observe_project, unit_id) for unit_id in ("s1", "s2")]
    for fact in facts:
        _place(observe_project, fact)
    review_id = str(uuid.uuid4())
    assign, noted, waited_on = store.assign, [], []

    with ThreadPoolExecutor(max_workers=1) as pool:

        def placing(*args, **fields):
            row = assign(*args, **fields)
            if not noted:
                # The batch has placed one unit and not the other.
                future, pid = second(
                    pool,
                    lambda: store.mark_suggestion(
                        observe_project, LENS, [fact.pk for fact in facts], review_id
                    ),
                )
                noted.append(future)
                waited_on.append(blocked_query(pid))
            return row

        monkeypatch.setattr(store, "assign", placing)
        sorted_in = resort.run_resort(
            str(observe_project.id), LENS, topic_ids=[str(added.id)]
        )
        assert noted[0].result(timeout=10) == 2

    assert _table(Project) in waited_on[0]
    assert sorted_in == {"moved": 2}
    for fact in facts:
        fact.refresh_from_db()
        assert fact.lens_readings[LENS]["suggestion"] == review_id
        assert fact.assignments.get(lens=LENS).topic_id == added.id
