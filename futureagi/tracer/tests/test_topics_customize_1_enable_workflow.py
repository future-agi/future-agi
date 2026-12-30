"""The activities that turn Topics on (``tfc.temporal.topics.enable``), run
as plain functions.

The first topics are written as taxonomy version 1 with their subtopics,
a unit-normalised centroid per topic and a fact plus assignments per read
unit; a lens that already has version 1 is skipped. The 30-day sort pages
this week before the rest, keeps the coverage share, leaves out units
already read and stops at the cap. Progress pauses a project whose credits
ran out; finishing turns it live; a failure turns it off.

Discovery, the facts store and ClickHouse are stubbed."""

from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.utils import timezone

import tracer.services.topics.same  # noqa: F401 - the store fixture patches its store
from tfc.temporal.topics import enable
from tracer.models import topics as topic_models
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.services import instant_eval_rows as rows
from tracer.services.topics import session_source, unread
from tracer.tests._topics import project_is_free

pytestmark = pytest.mark.django_db

needs_buildout = pytest.mark.skipif(
    not hasattr(topic_models, "TopicCentroid"),
    reason="needs the Topics buildout models (topics-2)",
)


class FakeFacts(list):
    """Enough of a fact queryset for the activities."""

    def order_by(self, *keys):
        if keys and keys[0] == "-started_at":
            return FakeFacts(sorted(self, key=lambda f: f.started_at, reverse=True))
        return FakeFacts(self)

    def values_list(self, *names, flat=False):
        if flat:
            return FakeFacts(getattr(f, names[0]) for f in self)
        return FakeFacts(tuple(getattr(f, n) for n in names) for f in self)

    def exclude(self, lens_readings__has_key=None):
        return FakeFacts(
            f for f in self if lens_readings__has_key not in (f.lens_readings or {})
        )

    def count(self):
        return len(self)


class FakeStore:
    canonical_unit_id = staticmethod(str)

    def lock_for_write(self, project, config):
        return config

    def lock_project(self, project):
        """No other writer here to wait for."""

    def __init__(self):
        self.rows: dict[str, SimpleNamespace] = {}
        self.assigned = []

    def upsert_fact(self, project, unit, unit_id, **fields):
        fact = self.rows.get(unit_id) or SimpleNamespace(
            pk=unit_id,
            unit_id=unit_id,
            unit=unit,
            lens_readings={},
            embeddings={},
            started_at=timezone.now(),
        )
        for key, value in fields.items():
            setattr(fact, key, value)
        self.rows[unit_id] = fact
        return fact

    def assign(self, project, lens, fact, topic_id, **kwargs):
        self.assigned.append((lens, fact.unit_id, topic_id, kwargs))

    def facts(self, project, *, unit=None, window=None, unit_ids=None):
        found = FakeFacts(self.rows.values())
        if unit_ids is not None:
            found = FakeFacts(f for f in found if f.unit_id in unit_ids)
        if window is not None:
            start, end = window
            found = FakeFacts(f for f in found if start <= f.started_at <= end)
        return found


def _reading(unit_id, want):
    return {
        "summary": f"Summary {unit_id}",
        "lenses": {"want": {"answer": want, "label": want.title()}},
        "outcome": "resolved",
        "sentiment": 4,
        "failure_present": False,
        "failure_mode": "None.",
        "language": "English",
        "evidence": [{"quote": "where is it", "supports": "want"}],
        "signals": {"reasked": True},
        "no_tool": False,
        "silent_failure": False,
        "reading_mode": "basic",
        "started_at": None,
        "user_id": "",
        "metrics": {},
    }


FOUND = {
    "population": 40,
    "sampled": 2,
    "summarised": 2,
    "unit": "sessions",
    "embed_model": "hash-v1",
    "topics": [
        {
            "lens": "want",
            "name": "Orders",
            "description": "Order questions.",
            "sessions": 2,
            "outcomes": {"resolved": 2},
            "session_ids": ["u1", "u2"],
            "named_by": "keywords",
            "subtopics": [
                {
                    "name": "Tracking",
                    "description": "",
                    "sessions": 1,
                    "outcomes": {"resolved": 1},
                    "session_ids": ["u1"],
                    "named_by": "keywords",
                }
            ],
        }
    ],
    "readings": {"u1": _reading("u1", "track"), "u2": _reading("u2", "cancel")},
    "vectors": {"want": {"u1": [1.0, 0.0], "u2": [0.0, 1.0]}},
}


class FakeDiscover:
    class EmbeddingsUnavailable(Exception):
        pass

    def __init__(self):
        self.calls = []

    def discover(self, project_id, **kwargs):
        self.calls.append(kwargs)
        return FOUND


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore()
    package = sys.modules["tracer.services.topics"]
    monkeypatch.setitem(sys.modules, "tracer.services.topics.store", fake)
    monkeypatch.setattr(package, "store", fake, raising=False)
    return fake


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(enable, "require_topics", lambda organization_id: None)
    monkeypatch.setattr(enable, "_map_on", lambda organization: False)
    monkeypatch.setattr(enable, "_unit_data", lambda *a: ({}, {}, {}))
    monkeypatch.setattr(enable, "_unit", lambda config, project: "sessions")
    billing = sys.modules.get("ee.agenthub.topics")
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", None)
    if billing is not None:
        monkeypatch.delattr(billing, "billing", raising=False)


@pytest.fixture
def config(observe_project):
    return TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.BACKFILLING,
        lenses=["want"],
        backfill_progress={
            "done": 0,
            "total": 100,
            "started_at": timezone.now().isoformat(),
        },
    )


# ─── Step 1 ──────────────────────────────────────────────────────────────────
@needs_buildout
def test_the_first_topics_are_written(observe_project, config, store, monkeypatch):
    from tracer.models.topics import TopicCentroid

    found = FakeDiscover()
    monkeypatch.setattr(enable, "_discover", lambda: found)
    config.agent_description = "Answers questions about parcels."
    config.save(update_fields=["backfill_progress"])

    result = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
    )

    assert result == {"topics": 2, "sampled": 2}
    assert found.calls[0]["keep"] is True
    assert found.calls[0]["agent_description"] == "Answers questions about parcels."
    assert found.calls[0]["unit"] == "sessions"
    version = TopicTaxonomyVersion.objects.get(project=observe_project, lens="want")
    assert version.version == 1
    assert version.source == TopicTaxonomySource.SETUP
    orders = Topic.objects.get(project=observe_project, name="Orders")
    tracking = Topic.objects.get(project=observe_project, name="Tracking")
    assert orders.parent_id is None
    assert tracking.parent_id == orders.id
    assert orders.created_version == 1
    assert orders.named_by == "keywords"
    centroids = {
        c.topic_id: c for c in TopicCentroid.objects.filter(project=observe_project)
    }
    half = 1 / math.sqrt(2)
    assert centroids[orders.id].vector == pytest.approx([half, half])
    assert centroids[orders.id].member_count == 2
    assert centroids[orders.id].embed_model == "hash-v1"
    assert centroids[tracking.id].vector == pytest.approx([1.0, 0.0])
    # A fact per read unit, with its reading and vector.
    assert set(store.rows) == {"u1", "u2"}
    fact = store.rows["u1"]
    assert fact.lens_readings == {"want": {"answer": "track", "label": "Track"}}
    assert fact.embeddings == {"want": [1.0, 0.0]}
    assert fact.reading_mode == "basic"
    assert fact.signals["reasked"] == 1
    # No failure, however the reading says so.
    assert fact.failure_mode == ""
    assert fact.quotes == [{"quote": "where is it", "turn": 0}]
    # Assigned by centroid in version 1: u1 into Tracking, u2 into Orders.
    by_unit = {unit_id: (topic_id, kw) for _, unit_id, topic_id, kw in store.assigned}
    assert by_unit["u1"][0] == str(orders.id)
    assert by_unit["u1"][1]["sub_topic_id"] == str(tracking.id)
    assert by_unit["u1"][1]["distance"] == pytest.approx(0.0)
    assert by_unit["u2"][0] == str(orders.id)
    assert by_unit["u2"][1]["sub_topic_id"] is None
    assert all(kw["assigned_by"] == "centroid" for _, _, _, kw in store.assigned)
    assert all(kw["taxonomy_version"] == 1 for _, _, _, kw in store.assigned)


@needs_buildout
@pytest.mark.parametrize("by_model, mode", [(3, "model"), (1, "basic")])
def test_the_project_reads_as_most_of_its_first_units_were(
    observe_project, config, store, monkeypatch, by_model, mode
):
    """A model that failed for one of the first units does not leave the
    project's pages without outcomes."""
    readings = {
        f"u{i}": {
            **_reading(f"u{i}", "track"),
            "reading_mode": "model" if i <= by_model else "basic",
        }
        for i in range(1, 5)
    }
    found = FakeDiscover()
    found.discover = lambda _project_id, **_kwargs: {
        **FOUND,
        "readings": readings,
        "vectors": {"want": {unit_id: [1.0, 0.0] for unit_id in readings}},
    }
    monkeypatch.setattr(enable, "_discover", lambda: found)

    enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
    )

    config.refresh_from_db()
    assert config.reading_mode == mode


@needs_buildout
def test_only_the_units_read_count_as_done(observe_project, config, store, monkeypatch):
    """Three were drawn and one could not be read: the sort starts from two,
    and its pages bring the third back."""
    found = FakeDiscover()
    found.discover = lambda _project_id, **_kwargs: {**FOUND, "sampled": 3}
    monkeypatch.setattr(enable, "_discover", lambda: found)

    result = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
    )

    assert result == {"topics": 2, "sampled": 2}
    config.refresh_from_db()
    assert unread.noted(config.backfill_progress) == {}


@needs_buildout
def test_the_first_sample_is_charged_once_for_each_start(
    observe_project, config, store, monkeypatch
):
    """Erased and turned on again, a project may be sampled alike. A retry
    within one start keeps its id."""
    from ee.agenthub.topics import drain
    from tracer.services.topics import erasure

    charged = []
    module = type(sys)("ee.agenthub.topics.billing")
    module.cap_reached = lambda organization, project, n_units: False
    module.owe_units = lambda *args: lambda: charged.append(args[-1])
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", module)
    monkeypatch.setattr(drain, "_gate_denied", lambda organization_id: False)
    read = {
        unit_id: {**reading, "reading_mode": "model"}
        for unit_id, reading in FOUND["readings"].items()
    }
    found = FakeDiscover()
    found.discover = lambda _project_id, **_kwargs: {**FOUND, "readings": read}
    monkeypatch.setattr(enable, "_discover", lambda: found)
    saved = TopicConfig.objects.filter(pk=config.pk)

    began = ["2026-12-20T09:00:00+00:00", "2026-12-20T15:00:00+00:00"]
    for started_at in (*began, began[1]):
        saved.update(enabled=False, status=TopicConfigStatus.OFF)
        erasure.erase_project(observe_project.id, accept_loss=True)
        saved.update(
            enabled=True,
            status=TopicConfigStatus.BACKFILLING,
            backfill_progress={"started_at": started_at},
        )
        enable.run_enable_discover({"project_id": str(observe_project.id)})

    first, again, retried = charged
    assert first != again
    assert again == retried


@needs_buildout
def test_a_sweeps_first_units_that_were_not_read_are_noted(
    observe_project, config, store, monkeypatch
):
    """The sweep goes on after the units it handed over, so the one that
    could not be read is tried again from the note."""
    found = FakeDiscover()
    monkeypatch.setattr(enable, "_discover", lambda: found)
    monkeypatch.setattr(enable, "_launch_layouts", lambda *_args: None)

    result = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "initial_ids": ["u1", "u2", "u3"]}
    )

    assert result["sampled"] == FOUND["sampled"]
    config.refresh_from_db()
    assert set(unread.noted(config.backfill_progress)) == {"u3"}


@needs_buildout
def test_a_lens_with_topics_already_is_skipped(
    observe_project, config, store, monkeypatch
):
    found = FakeDiscover()
    monkeypatch.setattr(enable, "_discover", lambda: found)
    TopicTaxonomyVersion.objects.create(project=observe_project, lens="want", version=1)

    result = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
    )

    assert result == {"topics": 0, "sampled": 0}
    assert found.calls == []
    assert not Topic.objects.filter(project=observe_project).exists()


@needs_buildout
@pytest.mark.parametrize("removal", ["tombstone_units", "erase_units"])
@pytest.mark.parametrize("lenses", [None, ["want"]], ids=["turned-on", "grouping"])
@pytest.mark.parametrize("read_again", [False, True], ids=["gone", "read-again"])
def test_a_unit_removed_while_discovery_reads_it_is_not_written_back(
    observe_project, config, monkeypatch, removal, lenses, read_again
):
    """Topics is turned on again with a grouping it had not sorted yet, or
    gains one: two units already have a fact, and one is removed (retention,
    an erasure) after discovery loaded its text. Neither a new fact nor one
    read since from what is left of it takes the words discovery read."""
    from tracer.services.topics import store as facts_store

    for unit_id in ("u1", "u2"):
        facts_store.upsert_fact(
            observe_project, "sessions", unit_id, summary=f"Before {unit_id}"
        )

    class Removing(FakeDiscover):
        def discover(self, project_id, **kwargs):
            found = super().discover(project_id, **kwargs)
            assert getattr(facts_store, removal)(project_id, ["u1"]) == 1
            if read_again:
                facts_store.upsert_fact(
                    observe_project, "sessions", "u1", summary="What is left"
                )
            return found

    monkeypatch.setattr(enable, "_discover", Removing)

    enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": lenses}
    )

    live = facts_store.facts(observe_project).order_by("unit_id")
    left = {fact.unit_id: fact for fact in live}
    assert list(left) == (["u1", "u2"] if read_again else ["u2"])
    assert left["u2"].lens_readings["want"]["answer"] == "cancel"
    if read_again:
        assert left["u1"].summary == "What is left"
        assert left["u1"].lens_readings == {}
    placed = facts_store.assignments(observe_project, "want")
    assert list(placed.values_list("unit_id", flat=True)) == ["u2"]


@needs_buildout
def test_units_that_had_no_fact_before_they_were_read_are_stored_without_naming_any(
    observe_project,
):
    """``held`` names the facts the units had before they were read. Left out,
    no unit had one: every reading is stored. A unit whose held fact is gone
    stays out."""
    from tracer.services.topics import store as facts_store

    def write(**held):
        return enable._write_facts(
            observe_project,
            "sessions",
            FOUND["readings"],
            FOUND["vectors"],
            ["want"],
            {},
            None,
            "hash-v1",
            merge_only=False,
            source_data=({}, {}, {}),
            **held,
        )

    assert write() == 2
    facts = facts_store.facts(observe_project)
    held = dict(facts.values_list("unit_id", "pk"))
    assert set(held) == {"u1", "u2"}

    facts_store.tombstone_units(str(observe_project.id), ["u1"])
    assert write(held=held) == 1
    assert list(facts.values_list("unit_id", flat=True)) == ["u2"]


@needs_buildout
@pytest.mark.parametrize("again", ["new", "whole", "set-up"])
def test_a_setup_that_keeps_an_older_answer_does_not_make_a_reading_new(
    observe_project, config, monkeypatch, again
):
    """A source delete finished late keeps what was read since it. Turned on
    again with a grouping it had not sorted yet, Topics reads a stored unit
    again and keeps its older answer to another grouping, which may quote what
    was deleted: such a reading does not count, unless its row is new."""
    from tracer.services.topics import store as facts_store

    older = {"short": {"answer": "Asked for a refund", "label": ""}}

    def read(**fields):
        facts_store.upsert_fact(observe_project, "sessions", "u1", **fields)

    read(lens_readings=older)
    deleted_at = timezone.now()
    if again == "new":
        facts_store.tombstone_units(str(observe_project.id), ["u1"])
        read(summary="What is left")
    if again == "whole":
        read(summary="What is left", lens_readings={})
    else:
        monkeypatch.setattr(enable, "_discover", FakeDiscover)
        enable.run_enable_discover(
            {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
        )
        kept = facts_store.facts(observe_project, unit_ids={"u1"}).get()
        assert kept.lens_readings["want"]["answer"] == "track"
        assert ("short" in kept.lens_readings) is (again == "set-up")

    counted = facts_store.read_since(observe_project, ["u1", "u2"], deleted_at)
    first_read = set() if again == "whole" else {"u2"}
    assert counted == (first_read if again == "set-up" else {"u1", *first_read})


@pytest.mark.django_db(transaction=True)
def test_the_first_topics_are_metered_once_the_project_is_free_again(
    observe_project, config, monkeypatch
):
    """The usage meter is on the network: what the setup read is recorded with
    the topics, and sent after their transaction."""
    recorded, free = [], []

    class Read(FakeDiscover):
        def discover(self, project_id, **kwargs):
            readings = {
                unit_id: {**reading, "reading_mode": "model"}
                for unit_id, reading in FOUND["readings"].items()
            }
            return {**FOUND, "readings": readings}

    def owe_units(organization, project, n_units, spend, source_id):
        recorded.append((connection.in_atomic_block, n_units))
        return lambda: free.append(project_is_free(observe_project))

    billing = type(sys)("ee.agenthub.topics.billing")
    billing.owe_units = owe_units
    billing.cap_reached = lambda *args, **kwargs: False
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", billing)
    monkeypatch.setattr("ee.agenthub.topics.billing", billing, raising=False)
    monkeypatch.setattr("ee.agenthub.topics.drain._gate_denied", lambda org_id: False)
    monkeypatch.setattr(enable, "_discover", Read)

    enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
    )

    assert (recorded, free) == ([(True, 2)], [True])


@needs_buildout
def test_a_new_attribute_grouping_is_sorted_with_no_model(
    observe_project, config, store, monkeypatch
):
    """A grouping split by an attribute: its first sort reads locally, never
    checks or charges credits, writes one topic per value and sorts each unit
    into its value's topic; how the project reads stays as it was."""
    plan = {
        "id": "plan",
        "name": "Plan",
        "question": "Which Plan is it?",
        "mode": "list",
        "labels": ["pro", "free"],
        "attribute": "plan",
    }
    TopicConfig.objects.filter(pk=config.pk).update(
        lenses=["want", plan], reading_mode="model"
    )
    for unit_id in ("u1", "u2"):
        store.upsert_fact(observe_project, "sessions", unit_id)
    values = {"u1": "pro", "u2": "free"}
    calls = []

    def discover(project_id, **kwargs):
        calls.append(kwargs)
        return {
            "population": 2,
            "sampled": 2,
            "summarised": 2,
            "unit": "sessions",
            "embed_model": "",
            "topics": [
                {
                    "lens": "plan",
                    "name": value,
                    "description": "",
                    "sessions": 1,
                    "outcomes": {"resolved": 1},
                    "session_ids": [unit_id],
                    "subtopics": [],
                }
                for unit_id, value in values.items()
            ],
            "readings": {
                unit_id: {
                    **_reading(unit_id, "track"),
                    "lenses": {"plan": {"answer": value, "label": value}},
                }
                for unit_id, value in values.items()
            },
            "vectors": {"plan": {}},
        }

    def never(*args, **kwargs):
        raise AssertionError("credits are neither checked nor charged")

    monkeypatch.setattr(
        enable,
        "_discover",
        lambda: SimpleNamespace(
            discover=discover,
            EmbeddingsUnavailable=FakeDiscover.EmbeddingsUnavailable,
        ),
    )
    monkeypatch.setattr(enable, "_cap_reached", never)
    monkeypatch.setattr(enable, "_charge", never)

    result = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": ["plan"]}
    )

    assert result == {"topics": 2, "sampled": 2}
    assert calls[0]["basic_only"] is True
    topics = Topic.objects.filter(project=observe_project, lens="plan")
    by_name = {topic.name: str(topic.id) for topic in topics}
    assert set(by_name) == {"pro", "free"}
    placed = {u: t for lens, u, t, _ in store.assigned if lens == "plan"}
    assert placed == {"u1": by_name["pro"], "u2": by_name["free"]}
    assert store.rows["u1"].lens_readings["plan"] == {"answer": "pro", "label": "pro"}
    assert TopicConfig.objects.get(pk=config.pk).reading_mode == "model"


def test_a_preview_gives_the_sample(observe_project, organization):
    from tracer.services.topics import setup_preview

    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )
    setup_preview.finish(
        preview_id,
        {
            "topics": [
                {
                    "lens": "want",
                    "name": "Orders",
                    "session_ids": ["a", "b"],
                    "subtopics": [{"name": "x", "session_ids": ["c"]}],
                },
                {"lens": "short", "name": "Refused", "session_ids": ["b", "d"]},
            ]
        },
        sessions_per_month=None,
    )

    ids = enable._preview_unit_ids(preview_id, observe_project.id)

    assert ids == ["a", "b", "c", "d"]
    assert enable._preview_unit_ids(preview_id, "another") is None
    # A preview of sessions says nothing about traces.
    assert enable._preview_unit_ids(preview_id, observe_project.id, "traces") is None


def test_unit_norm_mean():
    assert enable.unit_norm_mean([[2.0, 0.0], [0.0, 2.0]]) == pytest.approx(
        [1 / math.sqrt(2), 1 / math.sqrt(2)]
    )
    assert enable.unit_norm_mean([]) is None
    assert enable.unit_norm_mean([[1.0, 0.0], [-1.0, 0.0]]) is None


# ─── Step 2 ──────────────────────────────────────────────────────────────────
class Rows:
    def __init__(self, monkeypatch, picked, population=10):
        self.picked = picked
        self.population = population
        self.counted = []
        monkeypatch.setattr(rows, "count_population", self.count_population)
        monkeypatch.setattr(session_source, "pick_rows", self.pick_rows)

    def count_population(self, project_id, unit, filters, **kwargs):
        self.counted.append(filters)
        return rows.Population(self.population, False, None, None, filters)

    def pick_rows(self, project_id, unit, filters, *, n, after, **kwargs):
        return self.picked[:n]


def test_this_week_is_sorted_before_the_rest():
    assert enable.WINDOW_NAMES == ("recent", "older")


def test_a_page_keeps_the_share_and_leaves_out_read_units(
    observe_project, config, store, monkeypatch
):
    config.coverage_rate = 0.5
    config.save(update_fields=["coverage_rate"])
    low, high = 2**62, 2**63 + 2**62
    found = Rows(
        monkeypatch,
        [("u1", low), ("u2", high), ("u3", low), ("u4", low)],
        population=10,
    )
    store.upsert_fact(observe_project, "sessions", "u3")

    page = enable.run_backfill_ids(
        {
            "project_id": str(observe_project.id),
            "window": "recent",
            "after": None,
            "limit": 4,
            "lens": None,
            "queued": 0,
            "cap": 20000,
        }
    )

    assert page["unit_ids"] == ["u1", "u4"]
    assert page["next_after"] == low
    assert page["total"] == 5
    window = found.counted[0][-1]["filter_config"]["filter_value"]
    started = datetime.fromisoformat(config.backfill_progress["started_at"])
    assert window == [
        (started - timedelta(days=7)).isoformat(),
        started.isoformat(),
    ]


def test_a_page_cancelled_mid_sort_resumes_where_it_stopped(
    observe_project, config, store, monkeypatch
):
    """A start cancelled after some of a page's units were sorted reads the
    page again from the same cursor and hands out only the units still
    unsorted: the retry resumes instead of sorting them twice."""
    Rows(monkeypatch, [("u1", 1), ("u2", 2), ("u3", 3), ("u4", 4)], population=4)
    page_input = {
        "project_id": str(observe_project.id),
        "window": "recent",
        "after": None,
        "limit": 4,
        "lens": None,
        "queued": 0,
        "cap": 20000,
    }

    first = enable.run_backfill_ids(page_input)
    assert first["unit_ids"] == ["u1", "u2", "u3", "u4"]
    # The cancelled attempt had sorted two of them before it stopped.
    store.upsert_fact(observe_project, "sessions", "u1")
    store.upsert_fact(observe_project, "sessions", "u2")

    retried = enable.run_backfill_ids(page_input)

    assert retried["unit_ids"] == ["u3", "u4"]
    assert retried["next_after"] == first["next_after"]
    assert retried["total"] == first["total"]


def _page_error(name):
    from temporalio.exceptions import ActivityError, TimeoutType
    from temporalio.exceptions import TimeoutError as ActivityTimeoutError

    exc = ActivityError(
        "page failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type=name,
        activity_id="1",
        retry_state=None,
    )
    exc.__cause__ = ActivityTimeoutError(
        "activity StartToClose timeout",
        type=TimeoutType.START_TO_CLOSE,
        last_heartbeat_details=[],
    )
    return exc


def test_a_slow_page_gets_its_time_and_a_failed_start_is_recorded_patiently(
    monkeypatch,
):
    """A page reads for up to half an hour while it heartbeats (five minutes
    cancelled every attempt on a busy stack), and when the start fails
    anyway, the step that records it retries for minutes, not three
    30-second tries, so the project is left off and can be turned on again."""
    from asgiref.sync import async_to_sync
    from temporalio.exceptions import ActivityError

    calls = []

    async def execute(name, arg, **kwargs):
        calls.append((name, arg, kwargs))
        if name == "topics_enable_discover":
            return {"sampled": 0}
        if name == "topics_enable_backfill_ids":
            raise _page_error(name)
        return {}

    monkeypatch.setattr(enable.workflow, "execute_activity", execute)

    with pytest.raises(ActivityError):
        async_to_sync(enable._sort)({"project_id": "p"}, None)

    assert [name for name, _, _ in calls] == [
        "topics_enable_discover",
        "topics_enable_backfill_ids",
        "topics_enable_fail",
    ]
    page = calls[1][2]
    assert page["start_to_close_timeout"] == timedelta(minutes=30)
    assert page["heartbeat_timeout"] == enable.HEARTBEAT_TIMEOUT
    assert page["retry_policy"].maximum_attempts == 3
    assert page["retry_policy"].initial_interval >= timedelta(seconds=10)
    failed, fail = calls[2][1], calls[2][2]
    assert failed["reason"] == "start_failed"
    assert fail["start_to_close_timeout"] >= timedelta(minutes=5)
    assert fail["heartbeat_timeout"] == enable.HEARTBEAT_TIMEOUT
    assert fail["retry_policy"].maximum_attempts >= 10


def test_progress_and_finish_wait_out_a_busy_database(monkeypatch):
    from asgiref.sync import async_to_sync

    calls = []

    async def execute(name, arg, **kwargs):
        calls.append((name, kwargs))
        if name == "topics_enable_discover":
            return {"sampled": 0}
        if name == "topics_enable_backfill_ids":
            return {"unit_ids": [], "next_after": None, "total": 0}
        return {}

    monkeypatch.setattr(enable.workflow, "execute_activity", execute)

    assert async_to_sync(enable._sort)({"project_id": "p"}, None)["status"] == "live"

    steps = [
        kw
        for name, kw in calls
        if name in ("topics_enable_progress", "topics_enable_finish")
    ]
    # One progress write per window (this week, then the rest), then finish.
    assert len(steps) == 3
    for kw in steps:
        assert kw["start_to_close_timeout"] >= timedelta(minutes=5)
        assert kw["heartbeat_timeout"] == enable.HEARTBEAT_TIMEOUT
        assert kw["retry_policy"].maximum_attempts >= 5


def _first_sort(monkeypatch, pages, *, sampled=0, stop_after=None):
    """Runs a first sort over ``pages`` (the page step's answers, in order);
    returns its result, the steps it took and the progress it recorded.
    ``stop_after`` progress steps in, Topics reads as turned off."""
    from asgiref.sync import async_to_sync

    steps, seen, left = [], [], list(pages)

    async def execute(name, arg, **kwargs):
        steps.append(name.removeprefix("topics_").removeprefix("enable_"))
        if name == "topics_enable_discover":
            return {"sampled": sampled}
        if name == "topics_enable_backfill_ids":
            return left.pop(0)
        if name == "topics_enable_progress":
            seen.append((arg["done"], arg["total"]))
            return {"stopped": len(seen) == stop_after}
        return {}

    monkeypatch.setattr(enable.workflow, "execute_activity", execute)
    result = async_to_sync(enable._sort)({"project_id": "p"}, None)
    return result, steps, seen


def _ids(name, count, **page):
    found = {"unit_ids": [f"{name}{i}" for i in range(count)], "next_after": None}
    return {**found, "total": count, **page}


def test_the_progress_is_recorded_from_the_first_topics_and_after_each_batch(
    monkeypatch,
):
    """The page shows the first topics as soon as they are found and follows
    the sort 50 units at a time, not a page of up to 1,000: this week's 120
    units, then 60 older ones, 30 units of the sample among them."""
    result, steps, seen = _first_sort(
        monkeypatch,
        [_ids("new", 120, whole=210, kept=20), _ids("old", 60, kept=10)],
        sampled=30,
    )

    assert steps == (
        ["discover", "progress", "backfill_ids"]
        + ["drain_batch", "progress"] * 3
        + ["backfill_ids"]
        + ["drain_batch", "progress"] * 2
        + ["finish"]
    )
    # Against the whole sort from the first page on, so it only ever rises
    # and is full when the last unit is.
    assert seen == [
        (30, None),
        (80, 210),
        (130, 210),
        (150, 210),
        (200, 210),
        (210, 210),
    ]
    assert result == {"status": "live", "done": 210}


def test_a_project_turned_on_again_starts_from_what_it_kept(monkeypatch):
    _, _, seen = _first_sort(
        monkeypatch,
        [_ids("new", 10, whole=3440, kept=1000), _ids("old", 30, kept=2400)],
    )

    assert seen == [(1010, 3440), (3440, 3440)]


def test_a_sort_turned_off_stops_within_a_batch(monkeypatch):
    result, steps, _ = _first_sort(
        monkeypatch, [_ids("new", 1000, whole=1000)], stop_after=2
    )

    assert result == {"status": "stopped", "done": 100}
    assert steps.count("drain_batch") == 2
    assert "finish" not in steps


def test_a_sort_running_from_before_keeps_its_steps(monkeypatch):
    """A history recorded with one progress step a page replays on the same
    steps: the marker is not in it."""
    monkeypatch.setattr(enable.workflow, "in_workflow", lambda: True)
    monkeypatch.setattr(enable.workflow, "patched", lambda name: False)

    result, steps, seen = _first_sort(
        monkeypatch, [_ids("new", 120), _ids("old", 60)], sampled=30
    )

    assert steps == (
        ["discover", "backfill_ids"]
        + ["drain_batch"] * 3
        + ["progress", "backfill_ids"]
        + ["drain_batch"] * 2
        + ["progress", "finish"]
    )
    assert seen == [(150, 150), (210, 210)]
    assert result["status"] == "live"


def test_the_first_page_counts_the_whole_sort(
    observe_project, config, store, monkeypatch
):
    config.coverage_rate = 0.5
    config.save(update_fields=["coverage_rate"])
    found = Rows(monkeypatch, [("u1", 1), ("u2", 2)], population=300)
    store.upsert_fact(observe_project, "sessions", "u2")
    ask = {"project_id": str(observe_project.id), "lens": None}

    first = enable.run_backfill_ids({**ask, "window": "recent"})
    later = enable.run_backfill_ids({**ask, "window": "recent", "after": 2})
    older = enable.run_backfill_ids({**ask, "window": "older"})

    assert (first["whole"], first["kept"]) == (150, 1)
    assert later["whole"] is None
    assert older["whole"] is None
    # This week, the 30 days, then each later page its own window.
    started = datetime.fromisoformat(config.backfill_progress["started_at"])
    starts = [
        filters[-1]["filter_config"]["filter_value"][0] for filters in found.counted
    ]
    assert starts == [
        (started - timedelta(days=days)).isoformat() for days in (7, 30, 7, 30)
    ]


def test_the_sort_reads_only_the_saved_environment(
    observe_project, config, store, monkeypatch
):
    production = {
        "column_id": "deployment.environment",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "production",
            "col_type": "SPAN_ATTRIBUTE",
        },
    }
    config.environment = "production"
    config.save(update_fields=["environment"])
    found = Rows(monkeypatch, [("u1", 1)], population=10)

    enable.run_backfill_ids(
        {"project_id": str(observe_project.id), "window": "recent", "lens": None}
    )

    # This week's page: the environment, then its window.
    page, whole = found.counted
    assert page[:-1] == [production]
    assert page[-1]["column_id"] == "created_at"
    # The whole sort counts the same scope over the 30 days.
    assert whole[:-1] == [production]
    assert whole[-1]["column_id"] == "created_at"
    assert whole[-1] != page[-1]


def test_a_sort_goes_on_when_the_whole_of_it_cannot_be_counted(
    observe_project, config, store, monkeypatch
):
    found = Rows(monkeypatch, [("u1", 1)], population=1)
    count = found.count_population

    def once(*args, **kwargs):
        if found.counted:
            raise rows.PopulationUnavailable("too slow")
        return count(*args, **kwargs)

    monkeypatch.setattr(rows, "count_population", once)

    page = enable.run_backfill_ids(
        {"project_id": str(observe_project.id), "window": "recent", "lens": None}
    )

    assert page["unit_ids"] == ["u1"]
    assert page["whole"] is None


def test_the_counted_sort_replaces_what_the_preview_expected(observe_project, config):
    step = {"project_id": str(observe_project.id), "lens": None}

    enable.run_progress({**step, "done": 20, "total": None})
    config.refresh_from_db()
    assert config.backfill_progress["done"] == 20
    assert config.backfill_progress["total"] == 100

    enable.run_progress({**step, "done": 40, "total": 60, "whole": True})
    config.refresh_from_db()
    assert config.backfill_progress["total"] == 60


def test_the_settings_say_when_the_first_sort_stops_at_its_most(
    observe_project, config
):
    from tracer.views.topics.config import _backfill

    step = {"project_id": str(observe_project.id), "lens": None, "whole": True}
    enable.run_progress({**step, "done": 40, "total": 60})
    config.refresh_from_db()
    assert _backfill(config)["capped"] is False

    enable.run_progress({**step, "done": 40, "total": enable.BACKFILL_MAX_UNITS})
    config.refresh_from_db()
    assert _backfill(config)["capped"] is True


def test_the_older_window_is_days_8_to_30(observe_project, config, store, monkeypatch):
    found = Rows(monkeypatch, [])

    enable.run_backfill_ids(
        {"project_id": str(observe_project.id), "window": "older", "lens": None}
    )

    window = found.counted[0][-1]["filter_config"]["filter_value"]
    started = datetime.fromisoformat(config.backfill_progress["started_at"])
    assert window == [
        (started - timedelta(days=30)).isoformat(),
        (started - timedelta(days=7)).isoformat(),
    ]


def test_a_page_stops_at_the_cap(observe_project, config, store, monkeypatch):
    Rows(monkeypatch, [("u1", 1), ("u2", 2), ("u3", 3)], population=50_000)

    page = enable.run_backfill_ids(
        {
            "project_id": str(observe_project.id),
            "window": "recent",
            "limit": 3,
            "lens": None,
            "queued": 19_999,
            "cap": 20_000,
        }
    )

    assert page["unit_ids"] == ["u1"]
    assert page["total"] == 20_000


def test_a_new_lens_pages_the_facts_without_it(
    observe_project, config, store, monkeypatch
):
    now = timezone.now()
    stored = [{"want": {}}, {"want": {}, "plan": {}}, {"want": {}}]
    for i, readings in enumerate(stored):
        fact = store.upsert_fact(observe_project, "sessions", f"u{i}")
        fact.lens_readings = readings
        fact.started_at = now - timedelta(hours=i + 1)
    progress = dict(config.backfill_progress)
    progress["lenses"] = {"plan": {"done": 0, "started_at": now.isoformat()}}
    config.backfill_progress = progress
    config.save(update_fields=["backfill_progress"])

    page = enable.run_backfill_ids(
        {"project_id": str(observe_project.id), "window": "recent", "lens": "plan"}
    )

    assert page["unit_ids"] == ["u0", "u2"]
    assert page["total"] == 2
    assert page["next_after"] is None


def _plan_sort(config, *, enabled=True):
    now = timezone.now()
    plan = {"id": "plan", "question": "Which plan?", "enabled": enabled}
    config.lenses = ["want", plan]
    progress = dict(config.backfill_progress)
    progress["lenses"] = {"plan": {"done": 0, "started_at": now.isoformat()}}
    config.backfill_progress = progress
    config.save(update_fields=["lenses", "backfill_progress"])
    return now


def test_a_new_lens_counts_its_whole_30_days_on_the_first_page(
    observe_project, config, store
):
    now = _plan_sort(config)
    for unit_id, age, readings in [
        ("u0", timedelta(hours=1), {"want": {}}),
        ("u1", timedelta(days=10), {"want": {}}),
        ("u2", timedelta(hours=2), {"want": {}, "plan": {}}),
        ("u3", timedelta(days=12), {"want": {}}),
    ]:
        fact = store.upsert_fact(observe_project, "sessions", unit_id)
        fact.lens_readings = readings
        fact.started_at = now - age
    ask = {"project_id": str(observe_project.id), "lens": "plan"}

    recent = enable.run_backfill_ids({**ask, "window": "recent"})
    older = enable.run_backfill_ids({**ask, "window": "older"})

    # This week's page counts days 8-30 too, so the progress never reaches
    # 100% on this week and then falls back as the older days are counted.
    assert recent["unit_ids"] == ["u0"]
    assert recent["total"] == 3
    assert older["unit_ids"] == ["u1", "u3"]
    assert older["total"] == 0


def test_a_grouping_switched_off_gets_no_more_pages(observe_project, config, store):
    """No units, and the page keeps its place: if the grouping is back on
    before the progress step stops the sort, the page is read again rather
    than the rest of the window skipped."""
    now = _plan_sort(config, enabled=False)
    fact = store.upsert_fact(observe_project, "sessions", "u0")
    fact.lens_readings = {"want": {}}
    fact.started_at = now - timedelta(hours=1)
    ask = {"project_id": str(observe_project.id), "window": "recent", "lens": "plan"}

    first = enable.run_backfill_ids(ask)
    later = enable.run_backfill_ids({**ask, "after": 200})

    assert first == {"unit_ids": [], "next_after": 0, "total": 1}
    assert later["unit_ids"] == []
    assert later["next_after"] == 200


# ─── A grouping's sort, driven end to end ────────────────────────────────────
class SortRun:
    """Runs a grouping's sort (``_sort``) with the real page and progress
    steps over the real facts store, a unit to a page; the drain writes the
    grouping's reading and finishing is recorded. ``before``/``after`` map a
    page number to what happens just before or just after it is read."""

    def __init__(self, project, monkeypatch):
        self.project = project
        self.pages = 0
        self.before: dict = {}
        self.after: dict = {}
        self.seen: list[tuple[int, int]] = []
        self.finished = False
        monkeypatch.setattr(enable, "PAGE_LIMIT", 1)
        monkeypatch.setattr(enable.workflow, "execute_activity", self.execute)

    def _drain(self, unit_ids):
        from tracer.services.topics import store as facts

        for unit_id in unit_ids:
            fact = facts.facts(self.project, unit_ids={unit_id}).first()
            readings = {**(fact.lens_readings or {}), "plan": {"answer": "y"}}
            facts.upsert_fact(self.project, "sessions", unit_id, lens_readings=readings)

    def _progress(self, step):
        result = enable.run_progress(step)
        config = TopicConfig.objects.get(project=self.project)
        entry = config.backfill_progress["lenses"]["plan"]
        self.seen.append((entry["done"], entry.get("total")))
        return result

    async def execute(self, name, arg, **kwargs):
        from asgiref.sync import sync_to_async

        if name == "topics_enable_discover":
            return {"sampled": 0}
        if name == "topics_enable_backfill_ids":
            self.pages += 1
            if self.pages in self.before:
                await sync_to_async(self.before[self.pages])()
            page = await sync_to_async(enable.run_backfill_ids)(arg)
            if self.pages in self.after:
                await sync_to_async(self.after[self.pages])()
            return page
        if name == "topics_drain_batch":
            await sync_to_async(self._drain)(arg["unit_ids"])
            return {}
        if name == "topics_enable_progress":
            return await sync_to_async(self._progress)(arg)
        if name == "topics_enable_finish":
            self.finished = True
            return {}
        raise AssertionError(name)

    def run(self) -> dict:
        from asgiref.sync import async_to_sync

        return async_to_sync(enable._sort)({"project_id": str(self.project.id)}, "plan")

    def unread(self) -> list[str]:
        from tracer.services.topics import store as facts

        return sorted(
            facts.facts(self.project, unit="sessions")
            .exclude(lens_readings__has_key="plan")
            .values_list("unit_id", flat=True)
        )


def _read(project, now, ages: dict, plan=()):
    from tracer.services.topics import store as facts

    for unit_id, age in ages.items():
        readings = {"want": {"answer": "x"}}
        if unit_id in plan:
            readings["plan"] = {"answer": "y"}
        facts.upsert_fact(
            project,
            "sessions",
            unit_id,
            started_at=now - age,
            lens_readings=readings,
        )


def _switch_plan(project, enabled: bool):
    def switch():
        config = TopicConfig.objects.get(project=project)
        config.lenses = [
            "want",
            {"id": "plan", "question": "Which plan?", "enabled": enabled},
        ]
        config.save(update_fields=["lenses"])

    return switch


def test_a_grouping_sort_progress_never_goes_backwards(
    observe_project, config, monkeypatch
):
    """Over both windows, with a unit that already has the reading: the
    total is the whole 30 days from the first step, so the progress only
    rises and reaches 100% only once every unit is read."""
    now = _plan_sort(config)
    hour, day = timedelta(hours=1), timedelta(days=1)
    ages = {
        "u0": hour,
        "u1": 2 * hour,
        "u2": 3 * hour,
        "u5": 4 * hour,
        "u3": 10 * day,
        "u4": 12 * day,
    }
    _read(observe_project, now, ages, plan={"u5"})
    run = SortRun(observe_project, monkeypatch)

    assert run.run()["status"] == "live"

    assert run.finished
    assert run.unread() == []
    assert run.seen[0] == (1, 5)
    shares = [done / total for done, total in run.seen]
    assert shares == sorted(shares)
    first_full = shares.index(1.0)
    assert all(done == 5 for done, _ in run.seen[first_full:])


def test_a_grouping_switched_off_and_on_between_steps_sorts_the_rest(
    observe_project, config, monkeypatch
):
    """Switched off as a page is read and back on before its progress step:
    the sort goes on from that page, so no unit of the window is skipped."""
    now = _plan_sort(config)
    hour = timedelta(hours=1)
    _read(observe_project, now, {"u0": hour, "u1": 2 * hour, "u2": 3 * hour})
    run = SortRun(observe_project, monkeypatch)
    run.before[2] = _switch_plan(observe_project, False)
    run.after[2] = _switch_plan(observe_project, True)

    assert run.run()["status"] == "live"

    assert run.unread() == []
    assert run.seen[-1] == (3, 3)


def test_a_grouping_switched_off_mid_sort_stops_there(
    observe_project, config, monkeypatch
):
    now = _plan_sort(config)
    hour = timedelta(hours=1)
    _read(observe_project, now, {"u0": hour, "u1": 2 * hour, "u2": 3 * hour})
    run = SortRun(observe_project, monkeypatch)
    run.before[2] = _switch_plan(observe_project, False)

    assert run.run()["status"] == "stopped"

    assert not run.finished
    assert run.unread() == ["u1", "u2"]


def test_progress_stops_a_grouping_switched_off_meanwhile(observe_project, config):
    _plan_sort(config, enabled=False)

    result = enable.run_progress(
        {"project_id": str(observe_project.id), "done": 50, "total": 80, "lens": "plan"}
    )

    assert result == {"paused": False, "stopped": True}
    config.refresh_from_db()
    assert config.backfill_progress["lenses"]["plan"]["done"] == 0


def test_a_grouping_switched_off_before_its_first_topics_finds_none(
    observe_project, config, store
):
    _plan_sort(config, enabled=False)

    found = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "lenses": ["plan"]}
    )

    assert found == {"topics": 0, "sampled": 0}


# ─── Progress, finish, fail ──────────────────────────────────────────────────
def test_progress_pauses_when_credits_run_out(observe_project, config, monkeypatch):
    module = type(sys)("ee.agenthub.topics.billing")
    module.cap_reached = lambda organization, project: True
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", module)

    result = enable.run_progress(
        {"project_id": str(observe_project.id), "done": 50, "total": 80, "lens": None}
    )

    assert result == {"paused": True}
    config.refresh_from_db()
    assert config.status == TopicConfigStatus.PAUSED_CREDITS
    assert config.backfill_progress["done"] == 50
    # The total never shrinks below what was planned.
    assert config.backfill_progress["total"] == 100
    if hasattr(config, "paused_reason"):
        assert config.paused_reason == "credits"


def test_a_unit_whose_reading_failed_is_not_counted_as_done(observe_project, config):
    step = {"project_id": str(observe_project.id), "total": 80, "lens": None}
    now = timezone.now()
    unread.settle(config, failed=["a", "b"], through=[], now=now)

    enable.run_progress({**step, "done": 50})
    config.refresh_from_db()
    assert config.backfill_progress["done"] == 48

    # Read after all: done.
    unread.settle(config, failed=[], through=["a", "b"], now=now)
    enable.run_progress({**step, "done": 50})
    config.refresh_from_db()
    assert config.backfill_progress["done"] == 50


def test_progress_of_a_new_lens(observe_project, config):
    result = enable.run_progress(
        {"project_id": str(observe_project.id), "done": 3, "total": 9, "lens": "plan"}
    )

    assert result == {"paused": False}
    config.refresh_from_db()
    assert config.backfill_progress["lenses"]["plan"] == {"done": 3, "total": 9}
    assert config.status == TopicConfigStatus.BACKFILLING


def test_progress_stops_a_sort_turned_off_meanwhile(observe_project, config):
    config.status = TopicConfigStatus.OFF
    config.enabled = False
    config.save(update_fields=["status", "enabled"])

    result = enable.run_progress(
        {"project_id": str(observe_project.id), "done": 50, "total": 80, "lens": None}
    )

    assert result == {"paused": False, "stopped": True}
    config.refresh_from_db()
    assert config.backfill_progress["done"] == 0


def test_a_sort_turned_off_meanwhile_stays_off(observe_project, config):
    config.status = TopicConfigStatus.OFF
    config.enabled = False
    config.save(update_fields=["status", "enabled"])

    enable.run_finish({"project_id": str(observe_project.id), "lens": None})

    config.refresh_from_db()
    assert config.status == TopicConfigStatus.OFF
    assert config.enabled is False


def test_finishing_turns_topics_live(observe_project, config):
    enable.run_finish({"project_id": str(observe_project.id), "lens": None})

    config.refresh_from_db()
    assert config.status == TopicConfigStatus.LIVE
    assert config.backfill_progress["finished_at"]
    if hasattr(config, "enabled_at"):
        assert config.enabled_at is not None


def test_a_paused_project_stays_paused_when_it_finishes(observe_project, config):
    config.status = TopicConfigStatus.PAUSED_CREDITS
    config.save(update_fields=["status"])

    enable.run_finish({"project_id": str(observe_project.id), "lens": None})

    config.refresh_from_db()
    assert config.status == TopicConfigStatus.PAUSED_CREDITS


def test_a_failed_start_turns_topics_off(observe_project, config):
    enable.run_fail({"project_id": str(observe_project.id), "lens": None})

    config.refresh_from_db()
    assert config.status == TopicConfigStatus.OFF
    assert config.enabled is False
    assert config.backfill_progress == {}


def test_recording_a_failed_start_outlasts_a_busy_worker():
    """A start whose failure is never recorded stays "backfilling" with
    nothing running, and the setup page waits for ever: recording it has
    minutes per try and keeps trying for well over ten minutes. A page of
    unit ids heartbeats, so a slow read has room and a lost worker is not
    waited out."""
    policy = enable.FAIL_RETRY
    assert enable.FAIL_TIMEOUT >= timedelta(minutes=2)
    assert policy.maximum_attempts >= 10
    waits = timedelta(0)
    interval = policy.initial_interval
    for _ in range(policy.maximum_attempts - 1):
        waits += enable.FAIL_TIMEOUT + interval
        interval = min(interval * policy.backoff_coefficient, policy.maximum_interval)
    assert waits >= timedelta(minutes=10)
    assert enable.PAGE_TIMEOUT > enable.HEARTBEAT_TIMEOUT
    assert enable.PAGE_TIMEOUT >= timedelta(minutes=10)


def test_a_failed_start_keeps_why_for_the_setup_page(observe_project, config):
    """AI-assisted reading the managed models refuse (no Enterprise
    license) fails for good, and Topics goes back off saying so; any other
    failure says it could not start. A new start clears it."""
    from temporalio.exceptions import ApplicationError

    from ee.licensing.activation_client import ManagedServiceError

    refused = ManagedServiceError("NO_ENTERPRISE_LICENSE", "needs a license")
    try:
        try:
            raise refused
        except ManagedServiceError as exc:
            raise RuntimeError("summarising failed") from exc
    except RuntimeError as wrapped:
        assert enable._model_setup_failed(wrapped)
    assert not enable._model_setup_failed(RuntimeError("timeout"))

    def failed_with(code):
        return SimpleNamespace(cause=ApplicationError(code, code))

    assert enable.fail_reason(failed_with(enable.MODEL_CODE)) == "no_model"
    assert enable.fail_reason(failed_with("failed")) == "start_failed"
    assert enable.fail_reason(SimpleNamespace(cause=None)) == "start_failed"

    project_id = str(observe_project.id)
    enable.run_fail({"project_id": project_id, "lens": None, "reason": "no_model"})
    config.refresh_from_db()
    assert config.status == TopicConfigStatus.OFF
    assert config.paused_reason == "no_model"
    enable.run_fail({"project_id": project_id, "lens": None, "reason": "odd"})
    config.refresh_from_db()
    assert config.paused_reason == "start_failed"


def test_a_failed_lens_is_marked_and_kept(observe_project, config):
    enable.run_fail({"project_id": str(observe_project.id), "lens": "plan"})

    config.refresh_from_db()
    assert config.backfill_progress["lenses"]["plan"]["failed"] is True
    assert config.backfill_progress["lenses"]["plan"]["finished_at"]
    assert config.status == TopicConfigStatus.BACKFILLING
