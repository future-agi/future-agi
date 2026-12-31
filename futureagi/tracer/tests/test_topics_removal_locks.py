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

import concurrent.futures
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditLog
from mcp_server.api_executor import load_urlconf_outside_workspace
from tfc.temporal.topics import resort
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicCentroid,
    TopicConfig,
    TopicEdit,
    TopicMapLayout,
    TopicMapPoint,
    TopicReadingVerdict,
    TopicReviewItem,
    TopicSessionFact,
    TopicTaxonomyVersion,
)
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services import analysis_retention, trace_delete
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.services.topics import erasure, map_read, setup_preview, store, verdicts
from tracer.tests._topics import live, project_is_free, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_source_deletion_fence import blocked_query, worker
from tracer.tests.test_span_dual_write import (
    SINGLE_SPAN_INGEST,
    _InlinePool,
    _otel_span,
)
from tracer.views import trace_session
from tracer.views.project_version import _soft_delete_project_version_tree
from tracer.views.topics import enable as enable_views
from tracer.views.trace import _soft_delete_trace_tree
from tracer.views.trace_session import (
    TraceSessionView,
    _soft_delete_trace_session_tree,
)

pytestmark = pytest.mark.django_db(transaction=True)

LENS = "want"
VECTOR = [1.0, 0.0]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    # The first request of a process imports every view. Made by the second
    # side, that would take longer than ``blocked_query`` waits for it.
    load_urlconf_outside_workspace()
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


def _say(project, fact, person):
    return verdicts.say(
        project,
        "sessions",
        fact.unit_id,
        LENS,
        person,
        read_at=fact.read_at,
        verdict="wrong",
    )


def test_a_removal_waits_for_what_is_being_said_of_it_and_takes_that_too(
    observe_project, user
):
    fact = _fact(observe_project, "s1")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _say(observe_project, fact, user)):
            removed, pid = second(
                pool,
                lambda: store.tombstone_units(str(observe_project.id), ["s1"]),
            )
            assert _table(TopicSessionFact) in blocked_query(pid)
        assert removed.result(timeout=5) == 1

    assert not TopicReadingVerdict.objects.exists()


@pytest.mark.parametrize(
    "remove", [store.tombstone_units, store.erase_units], ids=["tombstoned", "erased"]
)
def test_nothing_is_said_of_a_unit_that_is_being_removed(observe_project, user, remove):
    fact = _fact(observe_project, "s1")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: remove(str(observe_project.id), ["s1"])):
            said, pid = second(pool, lambda: _say(observe_project, fact, user))
            assert _table(TopicSessionFact) in blocked_query(pid)
        with pytest.raises(verdicts.NoReading):
            said.result(timeout=5)

    assert not TopicReadingVerdict.objects.exists()


def test_a_word_is_kept_while_the_project_is_held(observe_project, user):
    """A long removal of other sessions, or a drain, holds the project: what a
    person says of a session does not wait for it."""
    fact = _fact(observe_project, "s1")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            future = pool.submit(
                worker, lambda: _say(observe_project, fact, user), Event(), []
            )
            assert future.result(timeout=5).pk == fact.pk

    assert TopicReadingVerdict.objects.get().actor_id == user.pk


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


def _read(project, unit_id) -> TopicSessionFact:
    """A unit read in the lens, with its vector."""
    return _fact(
        project,
        unit_id,
        lens_readings={LENS: {"answer": "A refund", "label": ""}},
        embeddings={LENS: VECTOR},
        embed_model="m1",
    )


def _sortable(project, monkeypatch, **fields) -> Topic:
    """A lens of one added topic, near every unit: a re-sort of it takes them
    all."""
    nearest_first = SimpleNamespace(
        nearest=lambda vectors, centroids, _: [
            (str(centroids[0].topic_id), 0.0) for _ in vectors
        ]
    )
    monkeypatch.setattr(
        resort,
        "_ee_modules",
        lambda: (nearest_first, SimpleNamespace(ASSIGN_MIN_SIM={"*": 0.5})),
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


def test_a_session_removed_during_a_re_sort_is_not_sorted_again(
    observe_project, monkeypatch
):
    """The pass sorts the sessions it loaded when it began: one deleted since
    gets no place, and no topic counts it."""
    added = _sortable(observe_project, monkeypatch)
    for unit_id in ("s1", "s2"):
        _place(observe_project, _read(observe_project, unit_id))
    lens_facts = resort._lens_facts

    def removed_meanwhile(*args):
        loaded = lens_facts(*args)
        store.tombstone_units(str(observe_project.id), ["s1"])
        return loaded

    monkeypatch.setattr(resort, "_lens_facts", removed_meanwhile)

    moved = resort.run_resort(str(observe_project.id), LENS, topic_ids=[str(added.id)])

    assert moved == {"moved": 1}
    placed = store.assignments(observe_project, LENS)
    assert list(placed.values_list("unit_id", "topic_id")) == [("s2", added.id)]
    assert TopicCentroid.objects.get(topic=added).member_count == 1


@pytest.mark.parametrize("drawn_before", [True, False], ids=["moved", "new"])
def test_a_unit_being_removed_gets_no_point_on_the_map(observe_project, drawn_before):
    """A layout reads its units' vectors, works out where they go, and only
    then writes: a unit removed by that time is left out."""
    map_job = pytest.importorskip("ee.agenthub.topics.map_job")
    facts = [_read(observe_project, unit_id) for unit_id in ("s1", "s2")]
    rows = [(fact.pk, fact.unit_id, (1.0, 1.0, 1.0)) for fact in facts]

    def write(version):
        return map_job.write_points(
            observe_project.pk,
            LENS,
            rows,
            placed=False,
            version=version,
            now=timezone.now(),
        )

    if drawn_before:
        assert write("v1") == 2
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: store.tombstone_units(str(observe_project.id), ["s1"])):
            written, pid = second(pool, lambda: write("v2"))
            assert _table(Project) in blocked_query(pid)
        assert written.result(timeout=10) == 1

    points = TopicMapPoint.objects.filter(project=observe_project)
    assert list(points.values_list("unit_id", "layout_version")) == [("s2", "v2")]


def _to_lay_out(project, *, old):
    """A lens with units enough for a layout, and ``old`` more on its map from
    before the days one covers. Returns ``map_job``."""
    map_job = pytest.importorskip("ee.agenthub.topics.map_job")
    live(project, embed_model="m1")
    for number in range(12):
        _place(project, _read(project, f"s{number}"))
    began = timezone.now() - timedelta(days=map_job.LAYOUT_DAYS + 1)
    for number in range(old):
        fact = _fact(project, f"old{number}", started_at=began)
        TopicMapPoint.objects.create(
            project=project, lens=LENS, fact=fact, unit_id=fact.unit_id
        )
    return map_job


def test_a_layout_waits_for_a_removal_before_it_takes_old_points_off_the_map(
    observe_project, monkeypatch
):
    """A removal of old units holds the project and takes their points in an
    order of its own: the layout must hold none of them meanwhile, and leaves
    those the removal took as they are."""
    import numpy as np

    map_job = _to_lay_out(observe_project, old=3)
    monkeypatch.setattr(
        map_job.map_layout, "layout", lambda matrix, _: np.zeros((len(matrix), 3))
    )
    # Nothing before the last step takes the project.
    monkeypatch.setattr(map_job, "write_points", lambda *args, **_: len(list(args[2])))
    monkeypatch.setattr(map_job, "_place", lambda *args, **_: 0)
    project_id = str(observe_project.id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: store.tombstone_units(project_id, ["old0"])):
            laid_out, pid = second(pool, lambda: map_job.layout_lens(project_id, LENS))
            assert _table(Project) in blocked_query(pid)
            assert store.tombstone_units(project_id, ["old1"]) == 1
        assert laid_out.result(timeout=10)["skipped"] is None

    points = TopicMapPoint.all_objects.filter(project=observe_project)
    assert points.filter(deleted=True).count() == 3
    laid_out_at = TopicConfig.objects.get(project=observe_project).last_layout_at
    [by_the_layout] = points.filter(deleted_at=laid_out_at)
    assert by_the_layout.unit_id == "old2"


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


def _public_delete(project, trace_ids):
    return trace_delete.delete_traces(
        project, trace_ids, actor=None, source=trace_delete.SOURCE_PUBLIC_API
    )


def test_a_public_delete_holds_no_trace_while_it_waits_for_the_project(
    observe_project,
):
    """Every other removal takes the project and then its traces."""
    trace = Trace.objects.create(project=observe_project)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            answer, pid = second(
                pool, lambda: _public_delete(observe_project, [str(trace.pk)])
            )
            assert _table(Project) in blocked_query(pid)
            assert Trace.objects.filter(pk=trace.pk).update(name="Read again") == 1
        assert answer.result(timeout=10) == ([str(trace.pk)], [])


@pytest.mark.parametrize("count", [1, 2], ids=["one-span", "batch"])
def test_a_first_session_being_stored_holds_no_trace_while_it_waits_for_the_project(
    auth_client, observe_project, monkeypatch, count
):
    """A span whose id redaction changed is stored in one transaction with the
    rest of its request, and a project's first session writes the project's
    session settings in it: not after a trace a removal is waiting for."""
    from tracer.views import observation_span as ingest

    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")
    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _InlinePool)
    prepare = ingest.prepare_otel_span
    monkeypatch.setattr(
        ingest,
        "prepare_otel_span",
        lambda *args, **options: {**prepare(*args, **options), "changed_pk": True},
    )
    Project.objects.filter(pk=observe_project.pk).update(session_config=[])
    traces = [Trace.objects.create(project=observe_project) for _ in range(count)]
    spans = [
        _otel_span(
            observe_project,
            trace_id=trace.pk.hex,
            span_id=uuid.uuid4().hex,
            session_name="first" if trace == traces[-1] else None,
        )
        for trace in traces
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            stored, pid = second(
                pool,
                lambda: auth_client.post(SINGLE_SPAN_INGEST, spans, format="json"),
            )
            assert _table(Project) in blocked_query(pid)
            of_request = Trace.objects.filter(project=observe_project)
            assert of_request.update(name="Read again") == count
        response = stored.result(timeout=10)

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert ObservationSpan.objects.filter(trace__in=traces).count() == count
    observe_project.refresh_from_db()
    assert observe_project.session_config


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


def test_a_refit_takes_the_next_version_after_a_change_that_holds_the_project(
    observe_project, monkeypatch
):
    """A person's change holds the project and then takes the lens's next
    version: the nightly refit must not have taken that number meanwhile."""
    from tracer.views.topics._common import next_version

    refit = pytest.importorskip("ee.agenthub.topics.refit")
    refunds = _sortable(observe_project, monkeypatch)
    # Another embedding model than the lens's: every centroid is rebuilt.
    monkeypatch.setattr(
        refit.embed, "embed_texts", lambda texts, **_: ([VECTOR for _ in texts], "m2")
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            refitted, pid = second(pool, lambda: refit.refit(observe_project.pk, LENS))
            assert _table(Project) in blocked_query(pid)
            assert next_version(observe_project, LENS) == 2
        assert refitted.result(timeout=10)["version"] == 3

    [centroid] = TopicCentroid.objects.filter(taxonomy_version__gt=1)
    assert (centroid.taxonomy_version, centroid.topic_id) == (3, refunds.pk)


@pytest.mark.parametrize("version", [1, 2], ids=["same-version", "next-version"])
def test_a_refit_leaves_a_topic_sorted_since_it_was_planned_to_the_next_one(
    observe_project, monkeypatch, version
):
    """A person's topic is added and sorted while the refit works its new
    centroids out: the refit's version, without it, would take it away from
    new units. So it writes none, and keeps the lens on the model it has."""
    from tracer.views.topics._common import next_version

    refit = pytest.importorskip("ee.agenthub.topics.refit")
    refunds = _sortable(observe_project, monkeypatch)
    monkeypatch.setattr(
        refit.embed, "embed_texts", lambda texts, **_: ([VECTOR for _ in texts], "m2")
    )

    def active():
        latest, rows = store.active_centroids(observe_project, LENS)
        config = TopicConfig.objects.get(project=observe_project)
        return latest, {row.topic_id for row in rows}, config.embed_model

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            refitted, pid = second(pool, lambda: refit.refit(observe_project.pk, LENS))
            assert _table(Project) in blocked_query(pid)
            added = topic(observe_project, "Late refunds", origin="user")
            if version == 2:
                assert next_version(observe_project, LENS) == version
            rows = [{"topic_id": t.pk, "vector": VECTOR} for t in (refunds, added)]
            store.write_centroids(observe_project, LENS, version, rows, "m1")
        done = refitted.result(timeout=10)

    assert (done["version"], done["skipped"]) == (version, "changed")
    assert active() == (version, {refunds.pk, added.pk}, "m1")
    again = refit.refit(observe_project.pk, LENS)
    assert again == {"version": version + 1, "drifted": True, "topics": 2}
    assert active() == (version + 1, {refunds.pk, added.pk}, "m2")


@pytest.mark.parametrize(
    ("model", "passes"),
    [("m1", 1), ("m2", 1), ("m1", 3)],
    ids=["last-pass", "last-pass-new-model", "first-pass"],
)
def test_a_topic_being_sorted_is_not_lost_to_a_refit_that_lands_first(
    observe_project, monkeypatch, model, passes
):
    """The re-sort has read the lens and not written its centroids yet, so
    the refit can't know of the topic it sorts. New units go by the refit's
    version: the topic is in it when the re-sort is done, on its last pass
    too, and what the refit wrote is left alone."""
    refit = pytest.importorskip("ee.agenthub.topics.refit")
    refunds = _sortable(observe_project, monkeypatch)
    for unit_id in ("s1", "s2"):
        _place(observe_project, _read(observe_project, unit_id))
    seed = {"vector": VECTOR, "embed_model": "m1"}
    added = topic(
        observe_project,
        "Late refunds",
        origin="user",
        origin_ref={"seed": seed},
        sort_progress={"started_at": timezone.now().isoformat(), "finished_at": None},
    )
    moved_to = [0.6, 0.8]
    monkeypatch.setattr(
        refit.embed,
        "embed_texts",
        lambda texts, **_: ([moved_to for _ in texts], model),
    )
    if model == "m1":
        # The topic drifted: its members' vectors are elsewhere by now.
        monkeypatch.setattr(
            refit, "_refreshed_vector", lambda *_: (refit._unit(moved_to), 9)
        )
    monkeypatch.setattr(resort, "MAX_PASSES", passes)
    project_id = str(observe_project.id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: refit.refit(observe_project.pk, LENS)) as refitted:
            sorted_in, pid = second(
                pool,
                lambda: resort.run_resort(project_id, LENS, topic_ids=[str(added.id)]),
            )
            assert _table(Project) in blocked_query(pid)
        assert sorted_in.result(timeout=10) == {"moved": 2}

    assert refitted["version"] == 2
    # A pass that is not the last writes nothing into the version it read once
    # that one is no longer the lens's.
    late = TopicCentroid.objects.filter(topic=added, taxonomy_version=1)
    assert late.exists() is (passes == 1)
    version, rows = store.active_centroids(observe_project, LENS)
    active = {row.topic_id: (row.embed_model, row.vector) for row in rows}
    assert version == 2 and set(active) == {refunds.pk, added.pk}
    kept, where = active[refunds.pk]
    assert kept == model and where == pytest.approx(moved_to)
    added.refresh_from_db()
    assert added.sort_progress["finished_at"] and "error" not in added.sort_progress
    if model == "m2":
        # Its centroid is of the old model until the next refit, which now
        # finds the topic in the lens.
        assert refit.refit(observe_project.pk, LENS)["topics"] == 2
        _, rows = store.active_centroids(observe_project, LENS)
        assert {row.embed_model for row in rows} == {"m2"}


def test_a_re_sort_writes_its_centroids_at_once_and_replaces_its_own(
    observe_project, monkeypatch
):
    """Every writer waits for the project meanwhile. A pass over the same
    version again keeps each topic's one row, with what it works out now."""
    _sortable(observe_project, monkeypatch)
    for name in ("Late refunds", "Returns"):
        seed = {"seed": {"vector": VECTOR, "embed_model": "m1"}}
        topic(observe_project, name, origin="user", origin_ref=seed)
    of_lens = TopicCentroid.objects.filter(project=observe_project, lens=LENS)

    def written():
        with CaptureQueriesContext(connection) as asked:
            resort.run_resort(str(observe_project.id), LENS, topic_ids=[])
        return [
            query["sql"]
            for query in asked
            if query["sql"].startswith(f'INSERT INTO "{_table(TopicCentroid)}"')
        ]

    assert len(written()) == 1
    first_rows = set(of_lens.values_list("pk", flat=True))
    assert len(first_rows) == 3
    of_lens.update(vector=[0.0, 2.0])
    assert len(written()) == 1
    assert set(of_lens.values_list("pk", flat=True)) == first_rows
    assert {tuple(vector) for vector in of_lens.values_list("vector", flat=True)} == {
        (0.0, 1.0)
    }


def _return_stranded(project, refunds):
    """A part taken out of a split gives its units back to the split topic."""
    split = topic(project, "All refunds")
    Topic.objects.filter(pk=refunds.pk).update(
        origin_ref={"split_from": str(split.pk), "removed": True}
    )
    return split, lambda: resort._return_stranded(project, LENS, 1, timezone.now())


def _suggested(project, **fields) -> TopicReviewItem:
    """A suggestion found in every unit there is, all of them in Other."""
    item = TopicReviewItem.objects.create(
        project=project, lens=LENS, proposed_name="Late refunds", **fields
    )
    TopicAssignment.objects.update(topic=None)
    facts = TopicSessionFact.objects.values_list("pk", flat=True)
    store.mark_suggestion(project, LENS, list(facts), item.id)
    return item


def _absorb(project, refunds):
    """A merged suggestion's units go into the topic it was merged into."""
    refit = pytest.importorskip("ee.agenthub.topics.refit")
    item = _suggested(project, state="merged", decided_at=timezone.now())
    TopicEdit.objects.create(
        project=project,
        lens=LENS,
        op="accept",
        payload={
            "review_id": str(item.id),
            "action": "merge",
            "topic_id": str(refunds.id),
        },
        taxonomy_version=1,
    )
    return refunds, lambda: refit.absorb_merged(project, LENS, timezone.now(), "m1")


def _claim(project, refunds):
    """A suggestion's units go into the topic it was added as."""
    item = _suggested(project)
    Topic.objects.filter(pk=refunds.pk).update(origin_ref={"review_id": str(item.id)})
    refunds.refresh_from_db()
    now = timezone.now()
    window = (now - timedelta(days=30), now)
    return refunds, lambda: resort._claim_members(
        store, project, LENS, [refunds], window, 1, now
    )


@pytest.mark.parametrize("move", [_return_stranded, _absorb, _claim])
def test_units_moved_together_wait_for_a_removal_and_leave_out_what_it_took(
    observe_project, move
):
    """The removal holds the project and then the places of its units: a move
    of many at once must hold none of them meanwhile."""
    refunds = topic(observe_project, "Refunds")
    for unit_id in ("s1", "s2"):
        _place(observe_project, _read(observe_project, unit_id), str(refunds.id))
    into, moving = move(observe_project, refunds)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            moved, pid = second(pool, moving)
            assert _table(Project) in blocked_query(pid)
            assert store.tombstone_units(str(observe_project.id), ["s1"]) == 1
        assert moved.result(timeout=10) == 1

    placed = store.assignments(observe_project, LENS)
    assert list(placed.values_list("unit_id", "topic_id")) == [("s2", into.id)]


# ─── The project is held briefly ─────────────────────────────────────────────
@pytest.mark.parametrize("take", [_absorb, _claim])
def test_a_suggestions_units_are_found_before_the_project_is_taken(
    observe_project, monkeypatch, take
):
    """They are known by a mark on their readings, so finding them looks at
    the reading of every unit in Other. One a person has placed by the time
    the project is taken is theirs."""
    refunds = topic(observe_project, "Refunds")
    facts = [_read(observe_project, unit_id) for unit_id in ("s1", "s2")]
    for fact in facts:
        _place(observe_project, fact)
    into, taking = take(observe_project, refunds)
    free = []

    def looking(execute, sql, params, many, context):
        if "suggestion" in str(params):
            free.append(project_is_free(observe_project))
        return execute(sql, params, many, context)

    lock = store.lock_project

    def locking(project):
        store.assign(
            project, LENS, facts[0], None, assigned_by="human", taxonomy_version=1
        )
        lock(project)

    monkeypatch.setattr(store, "lock_project", locking)
    with connection.execute_wrapper(looking):
        assert taking() == 1

    assert free[0] is True
    placed = store.assignments(observe_project, LENS).order_by("unit_id")
    assert list(placed.values_list("topic_id", "assigned_by"))[0] == (None, "human")
    assert placed.last().topic_id == into.id


def _absorb_by_centroid(project, refunds):
    """The nightly run moves the units near a merged suggestion into the topic
    it was merged into."""
    refit = pytest.importorskip("ee.agenthub.topics.refit")
    item = TopicReviewItem.objects.create(
        project=project,
        lens=LENS,
        proposed_name="Late refunds",
        centroid=VECTOR,
        embed_model="m1",
        state="merged",
        decided_at=timezone.now(),
    )
    TopicEdit.objects.create(
        project=project,
        lens=LENS,
        op="accept",
        payload={
            "review_id": str(item.id),
            "action": "merge",
            "topic_id": str(refunds.id),
        },
        taxonomy_version=1,
    )
    return lambda: refit.absorb_merged(project, LENS, timezone.now(), "m1")


def _resort(project, refunds):
    return lambda: _sort_into(None, project, refunds)


@pytest.mark.parametrize(
    "sort", [_resort, _absorb_by_centroid], ids=["re-sort", "refit"]
)
def test_sorting_holds_no_unit_a_persons_move_needs(observe_project, monkeypatch, sort):
    """A person's move holds the project and its topic, then takes the units
    one by one. Sorting takes a unit and then needs its topic, so it has to
    wait for the project before it takes any."""
    refunds = _sortable(observe_project, monkeypatch)
    facts = [_read(observe_project, unit_id) for unit_id in ("s1", "s2")]
    for fact in facts:
        _place(observe_project, fact)
    sorting = sort(observe_project, refunds)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            sorted_in, pid = second(pool, sorting)
            assert _table(Project) in blocked_query(pid)
            for fact in facts:
                store.assign(
                    observe_project,
                    LENS,
                    fact,
                    None,
                    assigned_by="human",
                    taxonomy_version=1,
                )
        sorted_in.result(timeout=10)

    # What the person placed meanwhile is theirs.
    rows = store.assignments(observe_project, LENS)
    assert set(rows.values_list("topic_id", "assigned_by")) == {(None, "human")}


def test_a_move_and_its_undo_read_no_words_and_no_vectors(auth_client, observe_project):
    """A move from the map can carry thousands of units, and reads them while
    it holds the project: only what placing them needs."""
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    for unit_id in ("s1", "s2"):
        _place(observe_project, _read(observe_project, unit_id))

    def edit(**change):
        scope = {"project_id": str(observe_project.id), "lens": LENS}
        with CaptureQueriesContext(connection) as asked:
            response = auth_client.post(
                "/tracer/topics/edits/", {**scope, **change}, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        of_units = [
            query["sql"]
            for query in asked
            if f'FROM "{_table(TopicSessionFact)}"' in query["sql"]
        ]
        assert of_units
        for column in ("embeddings", "lens_readings", "summary", "quotes"):
            assert not [sql for sql in of_units if f'"{column}"' in sql]
        return response.json()["result"]

    edit(op="move_session", unit_ids=["s1", "s2", "unread"], into=str(refunds.id))
    placed = store.assignments(observe_project, LENS)
    assert set(placed.values_list("topic_id", flat=True)) == {refunds.id}

    moved = TopicEdit.objects.get(project=observe_project, op="move_session")
    assert set(moved.payload["unit_ids"]) == {"s1", "s2"}
    assert moved.payload["skipped"] == ["unread"]
    edit(op="undo", edit_id=str(moved.id))
    assert set(placed.all().values_list("topic_id", flat=True)) == {None}


def test_a_move_from_the_map_finds_its_units_before_it_takes_the_project(
    auth_client, observe_project, monkeypatch
):
    """Finding the units a dot stands for can build the whole map, and reads
    ClickHouse for it: a delete or a trace's arrival must not wait for that."""
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    for unit_id in ("s1", "s2"):
        _place(observe_project, _read(observe_project, unit_id))
    free = []

    def represented_units(project, lens, dots, *, end):
        free.append(project_is_free(observe_project))
        return [*dots, "s2"]

    monkeypatch.setattr(map_read, "represented_units", represented_units)
    response = auth_client.post(
        "/tracer/topics/edits/",
        {
            "project_id": str(observe_project.id),
            "lens": LENS,
            "op": "move_session",
            "unit_ids": ["s1"],
            "into": str(refunds.id),
            "map_end": timezone.now().isoformat(),
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["moved"] == 2
    assert free == [True]


def _collector_trace(project, session):
    trace_delete._retire_ch_only_dependents(project, [str(uuid.uuid4())])


def _postgres_trace(project, session):
    _soft_delete_trace_tree([Trace.objects.create(project=project, session=session)])


def _public_postgres_trace(project, session):
    trace = Trace.objects.create(project=project, session=session)
    source = trace_delete.SOURCE_PUBLIC_API
    answer = trace_delete.delete_traces(
        project, [str(trace.id)], actor=None, source=source
    )
    assert answer == ([str(trace.id)], [])


def _postgres_session(project, session):
    _soft_delete_trace_session_tree([session])


def _clickhouse_session(project, session):
    TraceSession._base_manager.filter(pk=session.pk).delete()
    view = TraceSessionView()
    view.kwargs = {"pk": str(session.pk)}
    view._destroy_ch_only_session(SimpleNamespace())


def _project_version(project, session):
    version = ProjectVersion.objects.create(project=project, name="Run", version="v1")
    Trace.objects.create(project=project, session=session, project_version=version)
    _soft_delete_project_version_tree([version])


@pytest.mark.parametrize(
    "delete",
    [
        _collector_trace,
        _postgres_trace,
        _public_postgres_trace,
        _postgres_session,
        _clickhouse_session,
        _project_version,
    ],
)
def test_a_delete_asks_clickhouse_about_its_sessions_before_it_takes_the_project(
    observe_project, monkeypatch, delete
):
    """Which ids a session was merged with is a ClickHouse read, which can be
    slow: no transaction is open for it, and nothing waits on the project. Nor
    for marking the traces' own rows there."""
    session = TraceSession.objects.create(project=observe_project)
    fact = _fact(observe_project, str(session.pk))
    asked = []

    def ask(answer):
        def read(*args, **kwargs):
            asked.append((connection.in_atomic_block, project_is_free(observe_project)))
            return answer(*args)

        return read

    monkeypatch.setattr(
        collector_tombstones, "tombstone_trace_rows", ask(lambda *args: 0)
    )
    monkeypatch.setattr(
        collector_tombstones,
        "session_ids_of_traces",
        ask(lambda *args: [str(session.pk)]),
    )
    monkeypatch.setattr(
        analysis_retention,
        "_session_aliases",
        ask(lambda ids: {str(value): str(value) for value in ids}),
    )
    monkeypatch.setattr(
        trace_session,
        "_resolve_ch_session_fields",
        lambda *args: {"project_id": str(observe_project.id)},
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.curated_writer._get_client", Mock()
    )

    delete(observe_project, session)

    assert set(asked) == {(False, True)}
    assert TopicSessionFact._base_manager.get(pk=fact.pk).deleted


@pytest.fixture
def spans_of(observe_project, monkeypatch):
    """ClickHouse's live spans, ``{trace id: how many}``, and in ``asked``
    each count of them: of which traces, and whether anything was held."""
    live_spans: dict[str, int] = {}
    asked: list[tuple] = []

    def count(project_id, trace_ids, **_):
        held = connection.in_atomic_block or not project_is_free(observe_project)
        asked.append((list(trace_ids), held))
        return {t: live_spans[t] for t in trace_ids if t in live_spans}

    def tombstone(project_id, trace_ids, **_):
        return sum(live_spans.pop(trace_id, 0) for trace_id in trace_ids)

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(collector_tombstones, "live_span_counts", count)
    monkeypatch.setattr(collector_tombstones, "tombstone_spans", tombstone)
    monkeypatch.setattr(collector_tombstones, "tombstone_trace_rows", Mock())
    monkeypatch.setattr(collector_tombstones, "session_ids_of_traces", lambda *_: [])
    return SimpleNamespace(live=live_spans, asked=asked)


def test_a_public_delete_counts_clickhouse_spans_with_nothing_held(
    observe_project, spans_of
):
    in_both, collected, unknown = (str(uuid.uuid4()) for _ in range(3))
    Trace.objects.create(id=in_both, project=observe_project)
    spans_of.live.update({in_both: 2, collected: 3})

    answer = _public_delete(observe_project, [in_both, collected, unknown])

    assert answer == ([in_both, collected], [])
    assert spans_of.asked == [([collected, unknown], False)]


@pytest.mark.parametrize("still_live", [True, False], ids=["live", "gone"])
def test_a_trace_that_loses_its_row_meanwhile_is_deleted_if_clickhouse_has_it(
    observe_project, spans_of, still_live
):
    """Another removal takes the row of a trace this delete has not counted,
    since it had one. Its spans can outlive the row: then they go here, and
    only a trace with none left is not found."""
    lost, kept = (Trace.objects.create(project=observe_project) for _ in range(2))
    if still_live:
        spans_of.live[str(lost.pk)] = 3
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            answer, pid = second(
                pool,
                lambda: _public_delete(observe_project, [str(lost.pk), str(kept.pk)]),
            )
            assert _table(Project) in blocked_query(pid)
            Trace.objects.filter(pk=lost.pk).update(deleted=True)
        deleted, failed = answer.result(timeout=10)

    assert deleted == [str(kept.pk), *([str(lost.pk)] if still_live else [])]
    assert failed == [] and spans_of.live == {}
    assert spans_of.asked == [([str(lost.pk)], False)]


@pytest.mark.parametrize(
    "refusal", [trace_delete.DeleteTooLarge, trace_delete.DeleteUnavailable]
)
def test_a_refused_public_delete_changes_nothing(
    observe_project, settings, monkeypatch, spans_of, refusal
):
    """Too many spans in both stores together, or no count from ClickHouse."""
    trace = Trace.objects.create(project=observe_project)
    trace_ids = [str(trace.pk), str(uuid.uuid4())]
    spans_of.live[trace_ids[1]] = 3
    settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 2
    if refusal is trace_delete.DeleteUnavailable:
        down = Mock(side_effect=TimeoutError)
        monkeypatch.setattr(collector_tombstones, "live_span_counts", down)

    with pytest.raises(refusal):
        _public_delete(observe_project, trace_ids)

    trace.refresh_from_db()
    assert not trace.deleted and spans_of.live
    recorded = AuditLog.objects.filter(target_id=observe_project.pk)
    failed = [entry.metadata["trace_ids"] for entry in recorded]
    unavailable = refusal is trace_delete.DeleteUnavailable
    assert failed == ([trace_ids] if unavailable else [])


def _spans(trace, count):
    for _ in range(count):
        ObservationSpan.objects.create(
            id=uuid.uuid4().hex[:16],
            project=trace.project,
            trace=trace,
            name="reply",
            observation_type="llm",
            start_time=timezone.now(),
        )


def test_a_public_delete_of_too_many_spans_never_waits_for_the_project(
    observe_project, settings
):
    """Counting them can be slow, and it is refused: nobody waits for it."""
    trace = Trace.objects.create(project=observe_project)
    _spans(trace, 3)
    settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 2
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            refused, _ = second(
                pool, lambda: _public_delete(observe_project, [str(trace.pk)])
            )
            with pytest.raises(trace_delete.DeleteTooLarge):
                refused.result(timeout=5)

    trace.refresh_from_db()
    assert not trace.deleted


def test_spans_that_arrive_while_a_public_delete_waits_are_counted_too(
    observe_project, settings
):
    """The count made while the project is held is the one that decides. Like
    the first, it stops one span over the most a request may delete."""
    trace = Trace.objects.create(project=observe_project)
    _spans(trace, 2)
    settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 2
    counts = []

    def looking(execute, sql, params, many, context):
        if "COUNT(" in sql and _table(ObservationSpan) in sql:
            stops = "LIMIT 3" in sql and "ORDER BY" not in sql
            counts.append((connection.in_atomic_block, stops))
        return execute(sql, params, many, context)

    def deleting():
        with connection.execute_wrapper(looking):
            return _public_delete(observe_project, [str(trace.pk)])

    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            refused, pid = second(pool, deleting)
            assert _table(Project) in blocked_query(pid)
            _spans(trace, 4)
        with pytest.raises(trace_delete.DeleteTooLarge):
            refused.result(timeout=10)

    trace.refresh_from_db()
    assert not trace.deleted
    assert counts == [(False, True), (True, True)]


@pytest.mark.parametrize("stored", ["none", "live", "off"])
@pytest.mark.parametrize("change", ["enable", "settings"])
def test_setting_topics_up_counts_and_checks_credits_before_it_takes_the_project(
    auth_client, observe_project, monkeypatch, change, stored
):
    """A project's unit and its coverage are counted in ClickHouse, and its
    credits are asked of billing: none of that while the project is held."""
    if stored != "none":
        TopicConfig.objects.create(
            project=observe_project,
            enabled=stored == "live",
            status=stored,
            basic_only=False,
        )
    asked = {}

    def ask(name, answer):
        def read(*args):
            asked[name] = project_is_free(observe_project)
            return answer

        return read

    monkeypatch.setattr(setup_preview, "default_unit", ask("unit", "traces"))
    monkeypatch.setattr(
        enable_views, "_coverage", ask("sorted", {"sessions_sorted": 7})
    )
    monkeypatch.setattr(enable_views, "_cap_reached", ask("credits", False))
    monkeypatch.setattr(enable_views, "_start_enable", lambda *args: "workflow")
    body = {"project_id": str(observe_project.id)}
    if change == "enable":
        path = "/tracer/topics/setup/enable/"
        response = auth_client.post(path, {**body, "confirm": True}, format="json")
        wanted = {"none": "unit", "live": "sorted", "off": "credits"}[stored]
    else:
        path = "/tracer/topics/config/"
        response = auth_client.put(path, {**body, "readiness_s": 900}, format="json")
        wanted = "unit" if stored == "none" else None

    assert response.status_code == status.HTTP_200_OK, response.content
    assert set(asked.values()) <= {True}
    if wanted:
        assert wanted in asked
    if stored == "none":
        assert TopicConfig.objects.get(project=observe_project).unit == "traces"
    if (change, stored) == ("enable", "live"):
        assert response.json()["result"]["progress"] == {"done": 7, "total": 7}


def test_a_re_sort_lets_others_have_the_project_between_small_batches(
    observe_project, monkeypatch
):
    added = _sortable(observe_project, monkeypatch)
    for number in range(120):
        _place(observe_project, _read(observe_project, f"s{number}"))
    lock_project, assign, batches = store.lock_project, store.assign, []

    def locking(project):
        batches.append(0)
        lock_project(project)

    def placing(*args, **fields):
        batches[-1] += 1
        return assign(*args, **fields)

    monkeypatch.setattr(store, "lock_project", locking)
    monkeypatch.setattr(store, "assign", placing)
    moved = resort.run_resort(str(observe_project.id), LENS, topic_ids=[str(added.id)])

    assert moved == {"moved": 120}
    assert sum(batches) == 120
    # As many as a drain stores in one transaction.
    assert max(batches) <= 50


def test_a_map_is_laid_out_with_the_project_free_and_counts_the_units_left(
    observe_project, monkeypatch
):
    """Working a layout out can take minutes, and a unit can be removed
    meanwhile: the layout says how many points it really has."""
    import numpy as np

    map_job = _to_lay_out(observe_project, old=6)
    lock_project, free, batches = store.lock_project, [], []

    def laying_out(matrix, previous):
        free.append(project_is_free(observe_project))
        assert store.tombstone_units(str(observe_project.id), ["s0"]) == 1
        batches.clear()
        return np.arange(3.0 * len(matrix)).reshape(-1, 3)

    def locking(project):
        batches.append(project_is_free(observe_project))
        lock_project(project)

    monkeypatch.setattr(map_job.map_layout, "layout", laying_out)
    monkeypatch.setattr(map_job, "WRITE_BATCH", 5, raising=False)
    monkeypatch.setattr(store, "lock_project", locking)
    laid_out = map_job.layout_lens(str(observe_project.id), LENS)

    assert free == [True]
    # Free again before each batch: 12 units laid out, then 6 old ones retired.
    assert batches == [True] * (3 + 2)
    points = TopicMapPoint.objects.filter(project=observe_project)
    drawn = {f"s{number}" for number in range(1, 12)}
    assert set(points.values_list("unit_id", flat=True)) == drawn
    assert laid_out["points"] == 11
    assert TopicMapLayout.objects.get(project=observe_project).point_count == 11


# ─── What is written while a removal drops quotes ────────────────────────────
def test_dropping_a_removed_units_quotes_keeps_those_written_meanwhile(
    observe_project,
):
    """Retention drops what it removed with no lock of its own, while the
    nightly run writes new quotes, and a person asks for a new root cause,
    under the project's: neither is put back as it was."""
    item = TopicReviewItem.objects.create(
        project=observe_project,
        lens=LENS,
        proposed_name="Late refunds",
        quotes=[{"quote": "Old words", "session_id": "s1"}],
    )
    refunds = topic(
        observe_project,
        "Refunds",
        root_cause={"text": "Old", "evidence": [{"quote": "q", "unit_id": "s1"}]},
    )
    fresh = {"text": "New", "evidence": [{"quote": "New words", "unit_id": "s2"}]}
    with ThreadPoolExecutor(max_workers=1) as pool:
        with first(lambda: _hold_project(observe_project)):
            dropped, pid = second(
                pool, lambda: erasure.scrub_quotes(observe_project.id, ["s1"])
            )
            assert _table(Project) in blocked_query(pid)
            item.quotes = [{"quote": "New words", "session_id": "s2"}]
            item.save(update_fields=["quotes"])
            Topic.objects.filter(pk=refunds.pk).update(root_cause=fresh)
        dropped.result(timeout=10)

    item.refresh_from_db()
    refunds.refresh_from_db()
    assert item.quotes == [{"quote": "New words", "session_id": "s2"}]
    assert refunds.root_cause == fresh
