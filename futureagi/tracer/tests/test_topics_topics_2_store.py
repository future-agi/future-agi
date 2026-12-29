"""Topics' store (CONTRACT §2.2.1): readings keyed by canonical unit id,
assignments that never overwrite a person's move, merged topics followed to
their target, the topic list per unit, coverage, centroids, retention and
erasure, and the report bridge."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicConfig,
    TopicConfigStatus,
    TopicMapPoint,
    TopicReviewItem,
    TopicSessionFact,
    TopicStatus,
)
from tracer.services.topics import store
from tracer.services.topics.sweep import window_filter

pytestmark = pytest.mark.django_db

NOW = timezone.now()
WINDOW = (NOW - timedelta(days=7), NOW + timedelta(minutes=1))


def fact(project, unit_id, *, unit="sessions", started=None, **fields):
    return store.upsert_fact(
        project, unit, unit_id, started_at=started or NOW - timedelta(hours=1), **fields
    )


def topic(project, name, lens="want", **fields):
    return Topic.objects.create(project=project, lens=lens, name=name, **fields)


# ─── Writes ──────────────────────────────────────────────────────────────────
def test_unit_ids_are_canonical(observe_project):
    raw = "0B5C3A1E7D2F4C8A9E613F2A1B0C9D8E"
    reading = fact(observe_project, raw)
    assert reading.unit_id == "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"
    assert store.canonical_unit_id("  trace-abc ") == "trace-abc"
    found = store.facts(observe_project, unit_ids={raw})
    assert list(found) == [reading]


def test_a_second_reading_updates_the_same_fact_and_counts_the_read(observe_project):
    first = fact(observe_project, "s1", summary="first", outcome="resolved")
    second = fact(observe_project, "s1", summary="second", outcome="partial")
    assert second.pk == first.pk
    second.refresh_from_db()
    assert second.summary == "second"
    assert second.outcome == "partially_resolved"
    assert second.reads == 2
    assert TopicSessionFact.objects.count() == 1


def test_a_lens_merge_is_not_a_read(observe_project):
    fact(observe_project, "s1", lens_readings={"want": {"answer": "a", "label": ""}})
    merged = store.upsert_fact(
        observe_project,
        "sessions",
        "s1",
        lens_readings={"c1": {"answer": "b", "label": "B"}},
    )
    merged.refresh_from_db()
    assert merged.reads == 1
    assert merged.lens_readings == {"c1": {"answer": "b", "label": "B"}}


def test_unknown_fields_are_ignored_and_unknown_outcomes_are_unclear(observe_project):
    reading = fact(observe_project, "s1", nonsense=1, outcome="great")
    assert reading.outcome == "unclear"


def test_assign_writes_one_row_per_lens_and_copies_the_unit(observe_project):
    reading = fact(observe_project, "s1")
    refunds = topic(observe_project, "Refunds")
    row = store.assign(
        observe_project,
        "want",
        reading,
        str(refunds.id),
        distance=0.2,
        assigned_by="centroid",
        taxonomy_version=3,
    )
    again = store.assign(
        observe_project, "want", reading, None, assigned_by="refit", taxonomy_version=4
    )
    assert again.pk == row.pk
    again.refresh_from_db()
    assert again.topic_id is None
    assert again.unit_id == "s1"
    assert again.started_at == reading.started_at
    assert again.taxonomy_version == 4


def test_an_earlier_start_moves_every_assignment_of_the_unit(observe_project):
    """A session whose first spans arrive late begins earlier than was read:
    its place in every grouping says so too, also one this read does not sort
    again, so a week holds the same sessions in each."""
    reading = fact(observe_project, "s1")
    other = fact(observe_project, "s2")
    refunds = topic(observe_project, "Refunds")
    looked = topic(observe_project, "Looked up the order", lens="did")
    for row, lens, owner, by in (
        (reading, "want", refunds, "human"),
        (reading, "did", looked, "centroid"),
        (other, "want", refunds, "centroid"),
    ):
        store.assign(
            observe_project,
            lens,
            row,
            str(owner.id),
            assigned_by=by,
            taxonomy_version=1,
        )
    earlier = NOW - timedelta(days=3)

    fact(observe_project, "s1", started=earlier)

    starts = TopicAssignment.objects.values_list("unit_id", "lens", "started_at")
    assert {(unit, lens): at for unit, lens, at in starts} == {
        ("s1", "want"): earlier,
        ("s1", "did"): earlier,
        ("s2", "want"): other.started_at,
    }
    # Who placed it, and where, is as it was.
    kept = TopicAssignment.objects.get(unit_id="s1", lens="want")
    assert (kept.assigned_by, str(kept.topic_id)) == ("human", str(refunds.id))


def test_a_persons_move_is_never_overwritten_by_the_sorting(observe_project):
    reading = fact(observe_project, "s1")
    refunds = topic(observe_project, "Refunds")
    promos = topic(observe_project, "Promos")
    store.assign(
        observe_project,
        "want",
        reading,
        str(refunds.id),
        assigned_by="human",
        taxonomy_version=1,
    )
    kept = store.assign(
        observe_project,
        "want",
        reading,
        str(promos.id),
        assigned_by="centroid",
        taxonomy_version=2,
    )
    assert str(kept.topic_id) == str(refunds.id)
    moved = store.assign(
        observe_project,
        "want",
        reading,
        str(promos.id),
        assigned_by="human",
        taxonomy_version=3,
    )
    assert str(moved.topic_id) == str(promos.id)


def test_the_fact_scope_keeps_the_same_assignments(observe_project, project):
    refunds = topic(observe_project, "Refunds")
    inside = fact(observe_project, "s1")
    outside = fact(observe_project, "s2", started=NOW - timedelta(days=20))
    for reading in (inside, outside):
        store.assign(
            observe_project,
            "want",
            reading,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    store.tombstone_units(str(observe_project.id), ["s2"])
    plain = store.assignments(observe_project, "want", window=WINDOW)
    scoped = store.with_fact_scope(plain, observe_project, WINDOW)
    assert sorted(scoped.values_list("unit_id", flat=True)) == ["s1"]
    assert sorted(scoped.values_list("id", flat=True)) == sorted(
        plain.values_list("id", flat=True)
    )
    # Another project's facts are never in scope.
    assert not store.with_fact_scope(plain, project, WINDOW).exists()


def test_write_centroids_replaces_a_topics_centroid_in_a_version(observe_project):
    refunds = topic(observe_project, "Refunds")
    rows = [{"topic_id": str(refunds.id), "vector": [1, 0], "member_count": 4}]
    assert store.write_centroids(observe_project, "want", 2, rows, "hash-v1") == 1
    rows[0]["vector"] = [0, 1]
    store.write_centroids(observe_project, "want", 2, rows, "hash-v1")
    centroid = TopicCentroid.objects.get()
    assert centroid.vector == [0.0, 1.0]
    assert centroid.member_count == 4 and centroid.embed_model == "hash-v1"


# ─── Reads ───────────────────────────────────────────────────────────────────
def test_facts_filter_by_unit_and_window(observe_project):
    recent = fact(observe_project, "s1")
    fact(observe_project, "s2", started=NOW - timedelta(days=20))
    fact(observe_project, "t1", unit="traces")
    assert list(store.facts(observe_project, unit="sessions", window=WINDOW)) == [
        recent
    ]


# Hub filters now keep every matching unit (up to hundreds of thousands): a
# long list travels as one array, not one placeholder an id.
def test_a_long_unit_list_narrows_as_one_array(observe_project, monkeypatch):
    monkeypatch.setattr(store, "ID_ARRAY_MIN", 2)
    ids = [str(uuid.uuid4()) for _ in range(4)]
    for unit_id in ids[:3]:
        fact(observe_project, unit_id)
    wanted = set(ids[1:])
    qs = store.facts(observe_project, unit_ids=wanted)
    assert "= ANY(" in str(qs.query)
    assert {f.unit_id for f in qs} == set(ids[1:3])
    # Narrowed assignments read the same inside their joins.
    assert store.assignments(observe_project, "want", unit_ids=wanted).count() == 0
    # A short list binds each id.
    assert "= ANY(" not in str(store.facts(observe_project, unit_ids={ids[0]}).query)
    # An id holding a newline (the joined text's separator) still narrows.
    fact(observe_project, "odd\nid")
    odd = store.facts(observe_project, unit_ids={"odd\nid", ids[0], ids[3]})
    assert {f.unit_id for f in odd} == {"odd\nid", ids[0]}


def test_every_unit_of_a_window_reads_that_window_without_narrowing(observe_project):
    from tracer.services.topics.scope import AllUnits

    ids = [str(uuid.uuid4()) for _ in range(3)]
    for unit_id in ids:
        fact(observe_project, unit_id)
    # Only one id held: a read that narrowed to it would find one fact.
    every = AllUnits({ids[0]}, WINDOW)
    assert store.facts(observe_project, window=WINDOW, unit_ids=every).count() == 3
    # A window it does not cover is narrowed as any other set.
    wider = (WINDOW[0] - timedelta(days=1), WINDOW[1])
    assert store.facts(observe_project, window=wider, unit_ids=every).count() == 1
    assert store.facts(observe_project, unit_ids=every).count() == 1


def test_a_canonical_unit_id_is_kept_as_it_is():
    canonical = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e"
    assert store.canonical_unit_id(canonical) == canonical
    assert store.canonical_unit_id(canonical.upper()) == canonical
    assert store.canonical_unit_id("0b5c3a1e7d2f4c8a9e613f2a1b0c9d8e") == canonical


def test_assignments_follow_merged_topics_and_subtopics(observe_project):
    target = topic(observe_project, "Refunds")
    middle = topic(
        observe_project, "Refund delay", status=TopicStatus.MERGED, merged_into=target
    )
    old = topic(
        observe_project, "Refund late", status=TopicStatus.MERGED, merged_into=middle
    )
    sub = topic(observe_project, "Card refunds", parent=target)
    other = topic(observe_project, "Promos")
    for unit_id, into, sub_topic in (
        ("s1", target, None),
        ("s2", old, None),
        ("s3", other, sub),
        ("s4", None, None),
    ):
        store.assign(
            observe_project,
            "want",
            fact(observe_project, unit_id),
            str(into.id) if into else None,
            sub_topic_id=str(sub_topic.id) if sub_topic else None,
            assigned_by="centroid",
            taxonomy_version=1,
        )
    assert store.merge_map(observe_project, "want") == {
        str(middle.id): str(target.id),
        str(old.id): str(target.id),
    }
    assert store.resolve_topic(old).id == target.id
    rows = store.assignments(observe_project, "want", topic_ids=[str(target.id)])
    assert sorted(rows.values_list("unit_id", flat=True)) == ["s1", "s2"]
    by_sub = store.assignments(observe_project, "want", topic_ids=[str(sub.id)])
    assert list(by_sub.values_list("unit_id", flat=True)) == ["s3"]
    assert store.assignments(observe_project, "want").count() == 4
    assert store.assignments(observe_project, "want", include_other=False).count() == 3


def test_unit_ids_for_topic_are_newest_first_and_capped(observe_project):
    refunds = topic(observe_project, "Refunds")
    for hours in range(5):
        reading = fact(
            observe_project, f"s{hours}", started=NOW - timedelta(hours=hours + 1)
        )
        store.assign(
            observe_project,
            "want",
            reading,
            str(refunds.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    ids, truncated = store.unit_ids_for_topic(
        observe_project, "want", str(refunds.id), window=WINDOW, limit=3
    )
    assert ids == ["s0", "s1", "s2"]
    assert truncated is True
    ids, truncated = store.unit_ids_for_topic(
        observe_project, "want", str(refunds.id), window=WINDOW, limit=10
    )
    assert len(ids) == 5 and truncated is False


def test_topics_for_units(observe_project):
    TopicConfig.objects.create(project=observe_project, status=TopicConfigStatus.LIVE)
    target = topic(observe_project, "Refunds")
    merged = topic(
        observe_project, "Old refunds", status=TopicStatus.MERGED, merged_into=target
    )
    hidden = topic(observe_project, "Hidden one", status=TopicStatus.HIDDEN)
    sorting = topic(
        observe_project,
        "New one",
        lens="short",
        sort_progress={"started_at": NOW.isoformat(), "finished_at": None},
    )
    did = topic(observe_project, "Looked it up", lens="did")
    s1 = fact(observe_project, str(uuid.UUID(int=1)))
    s2 = fact(observe_project, "s2")
    s3 = fact(observe_project, "s3")
    store.assign(
        observe_project,
        "want",
        s1,
        str(merged.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    store.assign(
        observe_project,
        "short",
        s1,
        str(sorting.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    store.assign(
        observe_project,
        "did",
        s1,
        str(did.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    store.assign(
        observe_project,
        "want",
        s2,
        str(hidden.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    store.assign(
        observe_project, "want", s3, None, assigned_by="centroid", taxonomy_version=1
    )

    found = store.topics_for_units(
        observe_project, [str(uuid.UUID(int=1)).replace("-", ""), "s2", "s3", "nope"]
    )
    s1_key = str(uuid.UUID(int=1))
    assert sorted(found) == sorted([s1_key, "s2", "s3"])
    by_lens = {entry["lens"]: entry for entry in found[s1_key]}
    assert set(by_lens) == {"want", "short"}
    assert by_lens["want"] == {
        "lens": "want",
        "topic_id": str(target.id),
        "name": "Refunds",
        "status": "active",
        "sorting": False,
    }
    assert by_lens["short"]["sorting"] is True
    other = {
        "lens": "want",
        "topic_id": None,
        "name": "Other",
        "status": "other",
        "sorting": False,
    }
    assert found["s2"] == [other]
    assert found["s3"] == [other]
    only_did = store.topics_for_units(observe_project, [s1_key], ["did"])
    assert [entry["lens"] for entry in only_did[s1_key]] == ["did"]


def test_every_topic_reads_as_sorting_during_the_first_sort(observe_project):
    TopicConfig.objects.create(
        project=observe_project, status=TopicConfigStatus.BACKFILLING
    )
    refunds = topic(observe_project, "Refunds")
    reading = fact(observe_project, "s1")
    store.assign(
        observe_project,
        "want",
        reading,
        str(refunds.id),
        assigned_by="centroid",
        taxonomy_version=1,
    )
    assert store.topics_for_units(observe_project, ["s1"])["s1"][0]["sorting"] is True


def test_coverage(observe_project, monkeypatch):
    TopicConfig.objects.create(
        project=observe_project,
        status=TopicConfigStatus.BACKFILLING,
        backfill_progress={"done": 30, "total": 120, "started_at": NOW.isoformat()},
    )
    monkeypatch.setattr(store, "_coverage_total", lambda *args: 500)
    fact(observe_project, "s1")
    fact(observe_project, "s2", started=NOW - timedelta(days=10))
    found = store.coverage(observe_project)
    assert found["sessions_total"] == 500
    assert found["sessions_sorted"] == 1
    assert found["last_sorted_at"] is not None
    assert found["sorting"] == {"done": 30, "total": 120, "pct": 0.25}


def test_coverage_sums_topics_being_sorted_when_live(observe_project, monkeypatch):
    TopicConfig.objects.create(project=observe_project, status=TopicConfigStatus.LIVE)
    monkeypatch.setattr(store, "_coverage_total", lambda *args: None)
    topic(
        observe_project, "A", sort_progress={"done": 10, "total": 40, "started_at": "x"}
    )
    topic(
        observe_project,
        "B",
        sort_progress={"done": 5, "total": 10, "started_at": "x", "finished_at": "y"},
    )
    assert store.coverage(observe_project)["sorting"] == {
        "done": 10,
        "total": 40,
        "pct": 0.25,
    }
    Topic.objects.update(sort_progress={})
    assert store.coverage(observe_project)["sorting"] is None


def test_sorting_reads_the_topic_furthest_behind_not_a_sum(observe_project):
    """A re-sort sorts every one of its topics over the same sessions: 37
    topics of 3,572 sessions read as 3,572, not 132,164."""
    config = TopicConfig.objects.create(
        project=observe_project, status=TopicConfigStatus.LIVE
    )
    for name, done in (("A", 30), ("B", 10), ("C", 20)):
        topic(
            observe_project,
            name,
            sort_progress={"done": done, "total": 40, "started_at": "x"},
        )
    topic(
        observe_project,
        "Elsewhere",
        lens="short",
        sort_progress={"done": 0, "total": 40, "started_at": "x"},
    )

    assert store.sorting_progress(observe_project, config) == {
        "done": 0,
        "total": 40,
        "pct": 0.0,
    }
    assert store.sorting_progress(observe_project, config, "want") == {
        "done": 10,
        "total": 40,
        "pct": 0.25,
    }


def test_active_centroids_use_the_newest_version_with_rows(observe_project):
    keep = topic(observe_project, "Refunds")
    hidden = topic(observe_project, "Gone", status=TopicStatus.HIDDEN)
    for version in (1, 2):
        for each in (keep, hidden):
            TopicCentroid.objects.create(
                project=observe_project,
                lens="want",
                taxonomy_version=version,
                topic=each,
                vector=[1.0],
                embed_model="hash-v1",
            )
    # A person's edit made version 3 with no centroids.
    version, rows = store.active_centroids(observe_project, "want")
    assert version == 2
    assert [row.topic_id for row in rows] == [keep.id]
    assert store.active_centroids(observe_project, "short") == (0, [])


# ─── Retention and erasure ───────────────────────────────────────────────────
def test_tombstone_units_soft_deletes_and_counts(observe_project):
    reading = fact(observe_project, "s1")
    store.assign(
        observe_project,
        "want",
        reading,
        None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    TopicMapPoint.objects.create(
        project=observe_project, lens="want", fact=reading, unit_id="s1"
    )
    assert store.tombstone_units(str(observe_project.id), ["s1"]) == 1
    assert not TopicSessionFact.objects.exists()
    assert not TopicAssignment.objects.exists()
    assert not TopicMapPoint.objects.exists()
    assert TopicSessionFact.all_objects.filter(deleted=True).count() == 1
    assert store.tombstone_units(str(observe_project.id), ["s1"]) == 0


REMOVALS = {"tombstoned": store.tombstone_units, "erased": store.erase_units}


@pytest.mark.parametrize("removed", REMOVALS)
def test_a_fact_removed_since_it_was_loaded_is_placed_nowhere(observe_project, removed):
    """A re-sort, a refit or a person's move holds facts it loaded earlier:
    one removed meanwhile gets no assignment, and the others get theirs."""
    refunds = topic(observe_project, "Refunds")
    gone, kept = fact(observe_project, "s1"), fact(observe_project, "s2")
    REMOVALS[removed](str(observe_project.id), ["s1"])
    placing = {"assigned_by": "human", "taxonomy_version": 2}

    assert gone.deleted is False  # as loaded
    alone = store.assign(observe_project, "want", gone, str(refunds.id), **placing)
    placed = store.assign_many(
        observe_project, "want", [gone, kept], str(refunds.id), **placing
    )

    assert alone is None
    assert placed == 1
    live = store.assignments(observe_project, "want")
    assert list(live.values_list("unit_id", flat=True)) == ["s2"]


@pytest.mark.parametrize("removed", REMOVALS)
def test_a_reading_of_a_removed_fact_is_not_written_back(observe_project, removed):
    loaded = fact(observe_project, "s1", summary="Private words")
    REMOVALS[removed](str(observe_project.id), ["s1"])

    written = store.upsert_fact(
        observe_project,
        "sessions",
        "s1",
        replaces=loaded,
        lens_readings={"c1": {"answer": "Private words", "label": ""}},
    )

    assert written is None
    assert not TopicSessionFact.objects.exists()
    # Read again since: the newer reading is not given the older words either.
    newer = fact(observe_project, "s1", summary="Newer words")
    assert (
        store.upsert_fact(
            observe_project, "sessions", "s1", replaces=loaded, summary="Private words"
        )
        is None
    )
    newer.refresh_from_db()
    assert newer.summary == "Newer words" and newer.reads == 1
    # The fact it did load is updated as before.
    assert store.upsert_fact(
        observe_project, "sessions", "s1", replaces=newer, summary="Newest words"
    )
    newer.refresh_from_db()
    assert newer.summary == "Newest words" and newer.reads == 2


def test_erase_units_removes_rows_for_good_and_quotes_citing_them(observe_project):
    reading = fact(observe_project, "s1")
    store.assign(
        observe_project,
        "want",
        reading,
        None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    store.tombstone_units(str(observe_project.id), ["s1"])
    fact(observe_project, "s2")
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens="want",
        proposed_name="X",
        quotes=[{"quote": "a", "session_id": "s1"}, {"quote": "b", "session_id": "s9"}],
    )
    refunds = topic(
        observe_project,
        "Refunds",
        root_cause={"text": "t", "evidence": [{"quote": "q", "unit_id": "s1"}]},
    )
    assert store.erase_units(str(observe_project.id), ["s1"]) == 1
    assert not TopicSessionFact.all_objects.filter(unit_id="s1").exists()
    assert not TopicAssignment.all_objects.filter(unit_id="s1").exists()
    assert TopicSessionFact.objects.filter(unit_id="s2").exists()
    item.refresh_from_db()
    assert item.quotes == [{"quote": "b", "session_id": "s9"}]
    refunds.refresh_from_db()
    assert refunds.root_cause["evidence"] == []


@pytest.mark.parametrize(("removed", "count"), [("tombstoned", 2), ("erased", 3)])
def test_a_removal_looks_its_facts_up_by_index_while_it_holds_the_project(
    observe_project, removed, count
):
    """Every writer of the project waits until a removal is done, so what it
    asks for once it holds the project is what the indexes find: facts by their
    own ids, or units with the kind they are of. An erasure reads those
    tombstoned before, which no index finds, ahead of it."""
    fact(observe_project, "s1", summary="Read before")
    store.tombstone_units(str(observe_project.id), ["s1"])
    fact(observe_project, "s1")
    fact(observe_project, "t1", unit="traces")
    kept = fact(observe_project, "s2")

    with CaptureQueriesContext(connection) as asked:
        found = REMOVALS[removed](str(observe_project.id), ["s1", "t1"])

    assert found == count
    assert list(TopicSessionFact.objects.all()) == [kept]
    said = [query["sql"] for query in asked]
    held = next(n for n, sql in enumerate(said) if "FOR NO KEY UPDATE" in sql)
    assert '"tracer_project"' in said[held]
    of_facts = [
        sql.partition(" WHERE ")[2]
        for sql in said[held:]
        if sql.startswith(
            (
                'SELECT "tracer_topic_session_fact"',
                'UPDATE "tracer_topic_session_fact"',
                'DELETE FROM "tracer_topic_session_fact"',
            )
        )
    ]
    assert of_facts
    for where in of_facts:
        assert '"unit" IN' in where or '"id" IN' in where, where


# ─── The report bridge ───────────────────────────────────────────────────────
def test_report_facts_read_a_runs_kept_units(observe_project, organization, workspace):
    config = InsightConfig.objects.create(
        project=observe_project,
        organization=organization,
        workspace=workspace,
        name="What users want",
        unit="sessions",
        lens="usage",
        question="What?",
    )
    run = InsightRun.objects.create(
        config=config,
        project=observe_project,
        organization=organization,
        workspace=workspace,
        unit="sessions",
        status="completed",
    )
    InsightUnit.objects.create(
        run=run,
        unit_id="s1",
        status="done",
        included=True,
        time=NOW,
        facets={
            "outcome": "partially_resolved",
            "sentiment": 4,
            "failure_present": True,
        },
        metrics={"cost": 0.12, "latency_ms": 900},
        category_id="c1",
        sub_category_id="",
    )
    InsightUnit.objects.create(run=run, unit_id="s2", status="failed", included=True)
    InsightUnit.objects.create(run=run, unit_id="s3", status="done", included=False)
    rows = store.report_facts(run, "want")
    assert len(rows) == 1
    row = rows[0]
    assert row["unit_id"] == "s1"
    assert row["outcome"] == "partial"
    assert row["sentiment"] == 4
    assert row["failure_present"] is True
    assert row["metrics"] == {"cost_usd": 0.12, "latency_ms": 900}
    assert row["topic_id"] == "c1" and row["sub_topic_id"] is None
    assert row["feeling"] == "" and row["signals"] == {} and row["attrs"] == {}


@pytest.fixture
def began(monkeypatch):
    """How many sessions Observe holds that began in the week, and what was
    asked to count them."""
    from tracer.services.topics import session_source

    half_past = NOW.replace(minute=30, second=0, microsecond=0)
    week = SimpleNamespace(count=0, asked=[], now=half_past)
    monkeypatch.setattr(store, "timezone", SimpleNamespace(now=lambda: week.now))

    def count_started(project_id, unit, filters, start):
        week.asked.append((unit, filters, start))
        if isinstance(week.count, Exception):
            raise week.count
        return week.count

    monkeypatch.setattr(session_source, "count_started", count_started)
    return week


def coverage_of(project) -> tuple:
    found = store.coverage(project)
    return found["sessions_sorted"], found["sessions_total"]


def test_coverage_sets_the_read_against_those_that_began_in_the_week(
    observe_project, began
):
    """Counted once an hour, up to that hour: a session read in between takes
    one from those not read, and one that began since is not missing yet."""
    began.count = 3
    fact(observe_project, "first")
    assert coverage_of(observe_project) == (1, 3)
    fact(observe_project, "second")
    assert coverage_of(observe_project) == (2, 3)
    fact(observe_project, "just now", started=began.now - timedelta(minutes=5))
    assert coverage_of(observe_project) == (3, 4)
    # Read, but begun before the week: in neither number.
    fact(observe_project, "long", started=NOW - timedelta(days=9))
    assert coverage_of(observe_project) == (3, 4)

    # The page's week: it ends on the next whole hour, so one that began in
    # its first hour a week ago is in no count of either.
    fact(
        observe_project,
        "a week ago",
        started=began.now - timedelta(days=7) + timedelta(minutes=10),
    )
    assert coverage_of(observe_project) == (3, 4)
    hour = began.now.replace(minute=0)
    week = (hour - timedelta(days=7) + timedelta(hours=1), hour)
    assert began.asked == [("sessions", [window_filter(*week)], week[0])]
    # The next hour has a count of its own.
    began.now += timedelta(hours=1)
    began.count = 5
    assert coverage_of(observe_project) == (3, 5)


def test_coverage_counts_the_week_again_when_its_count_cannot_hold(
    observe_project, began
):
    began.count = 2
    fact(observe_project, "first")
    fact(observe_project, "second")
    assert coverage_of(observe_project) == (2, 2)
    # One was erased, here and in Observe.
    store.tombstone_units(str(observe_project.pk), ["first"])
    began.count = 1
    assert coverage_of(observe_project) == (1, 1)
    # One that began in the week came late.
    fact(observe_project, "late")
    began.count = 2
    assert coverage_of(observe_project) == (2, 2)
    assert len(began.asked) == 3
    # More read than Observe holds: no total, and not asked for by every page.
    fact(observe_project, "newer")
    assert coverage_of(observe_project) == (3, None)
    assert coverage_of(observe_project) == (3, None)
    assert len(began.asked) == 4


def test_coverage_without_a_count_has_no_total(observe_project, began):
    began.count = RuntimeError("ClickHouse is away")
    fact(observe_project, "first")
    for _ in range(3):
        assert coverage_of(observe_project) == (1, None)
    assert len(began.asked) == 1
