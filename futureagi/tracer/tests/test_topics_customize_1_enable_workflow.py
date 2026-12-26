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

import tracer.services.topics  # noqa: F401 - the store fixture patches it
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
from tracer.services.topics import session_source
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
    def lock_for_write(self, project, config):
        return config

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

    result = enable.run_enable_discover(
        {"project_id": str(observe_project.id), "preview_id": None, "lenses": None}
    )

    assert result == {"topics": 2, "sampled": 2}
    assert found.calls[0]["keep"] is True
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


def test_a_failed_lens_is_marked_and_kept(observe_project, config):
    enable.run_fail({"project_id": str(observe_project.id), "lens": "plan"})

    config.refresh_from_db()
    assert config.backfill_progress["lenses"]["plan"]["failed"] is True
    assert config.backfill_progress["lenses"]["plan"]["finished_at"]
    assert config.status == TopicConfigStatus.BACKFILLING
