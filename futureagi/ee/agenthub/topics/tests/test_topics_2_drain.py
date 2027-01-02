"""``drain_units`` end to end (CONTRACT §2.2.14, C3, Q2): units read, stored
and sorted; their numbers, attributes and evals merged in; billing only for
model reads; a project out of credits paused before reading; live units
read only when finished and with new activity; basic reading when the model
may not be used or fails three times in a row; a new grouping merged into
stored readings.

The unit loader, the unit data reads, the model call, the embedding and
billing are fakes; facts, assignments and centroids are real rows."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from ee.agenthub.insights import units as insights_units
from ee.agenthub.insights.llm import InsightModelError
from ee.agenthub.insights.units import UnitText
from ee.agenthub.topics import choose, discover, drain, read, summarise
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicConfigStatus,
    TopicSessionFact,
)
from tracer.services.topics import erasure, measures, store, sweep, unit_data, unread
from tracer.services.topics.same import MARK
from tracer.tests._topics import project_is_free
from tracer.utils import pii_scrubber
from tracer.utils.pii_scrubber import PIIScrubError

E1 = [1.0, 0.0, 0.0]
TEXT = (
    "[Turn 1] User: Where is my refund?\n"
    "Assistant: It is on its way.\n\n"
    "[Turn 2] User: Thanks, that helps."
)
WANT_ANSWER = "Know where their refund is"
# As they are: ``World`` puts a fake in their place.
UNIT_DATA = drain._unit_data
READ_UNIT = read.read_unit


def model_reading(lenses) -> dict:
    return {
        "lenses": {
            lens["id"]: (
                {"answer": WANT_ANSWER, "label": "Refund status"}
                if lens["id"] == "want"
                else {"answer": "On the pro plan", "label": "Pro"}
            )
            for lens in lenses
        },
        "summary": "The user asked about a refund.",
        "outcome": "resolved",
        "sentiment": 4,
        "failure_present": False,
        "failure_basis": "none",
        "failure_mode": "none",
        "language": "English",
        "evidence": [{"quote": "Thanks, that helps.", "supports": "summary"}],
        "signals": {"reasked": 1, "corrected": 0, "left_mid": 0, "asked_human": 0},
        "no_tool": False,
        "silent_failure": False,
        "feeling": "satisfied",
        "broke_turn": None,
    }


class Billing:
    """``ee.agenthub.topics.billing`` as the drain calls it."""

    def __init__(self, *, cap=False, applies=True):
        self.cap = cap
        self.on = applies
        self.charged = []
        self.paused = []

    def applies(self, organization):
        return self.on

    def cap_reached(self, organization, project, *, n_units=50):
        return self.cap

    def owe_units(self, organization, project, n_units, spend, source_id):
        def send():
            self.charged.append((n_units, source_id))
            return 0.25 * n_units

        return send

    def pause_for_credits(self, config):
        self.paused.append(str(config.pk))


class World:
    def __init__(self, monkeypatch):
        self.now = timezone.now()
        self.gate_denied = False
        self.billing = None
        self.fail: set[str] = set()
        # Units the loader gives empty text or nothing.
        self.empty: set[str] = set()
        self.missing: set[str] = set()
        # What a unit says; each says something of its own unless set here.
        self.says: dict[str, str] = {}
        self.numbers: dict[str, dict] = {}
        self.loaded = []
        self.data_calls = []
        self.read_calls = []
        self.told = []
        self.embedded = []
        monkeypatch.setattr(drain, "WORKERS", 1)
        monkeypatch.setattr(drain, "_map_on", lambda organization: False)
        monkeypatch.setattr(
            drain, "_gate_denied", lambda organization_id: self.gate_denied
        )
        monkeypatch.setattr(drain, "_billing", lambda: self.billing)
        monkeypatch.setattr(drain, "_load_units", self.load)
        monkeypatch.setattr(drain, "_unit_data", self.unit_data)
        monkeypatch.setattr(read, "read_unit", self.read_unit)
        monkeypatch.setattr(drain.embed, "embed_texts", self.embed_texts)
        monkeypatch.setattr(choose, "chat_json", self.pick)

    def pick(self, system, prompt, **kwargs):
        """The model that sorts answers can't be reached: vectors do it."""
        raise InsightModelError("The model could not be used")

    def load(self, project_id, unit, unit_ids, redact_pii):
        self.loaded.append((unit, list(unit_ids)))
        loaded = {}
        for unit_id in unit_ids:
            if unit_id in self.missing:
                continue
            said = self.says.get(
                unit_id, f"{TEXT}\n\n[Turn 3] User: Bye from {unit_id}"
            )
            loaded[unit_id] = UnitText(
                unit_id=unit_id,
                content="" if unit_id in self.empty else said,
                user_id=f"user-{unit_id}",
                time=self.now - timedelta(hours=2),
                source_created_at=self.now - timedelta(hours=2),
            )
        return loaded

    def numbers_of(self, unit_id) -> dict:
        return self.numbers.get(
            unit_id,
            {
                "cost_usd": 0.02,
                "latency_ms": 900,
                "tokens": 1200,
                "started_at": (self.now - timedelta(hours=2)).isoformat(),
                "last_seen_at": (self.now - timedelta(hours=1)).isoformat(),
            },
        )

    def unit_data(self, project_id, unit, unit_ids, window):
        self.data_calls.append(list(unit_ids))
        return (
            {unit_id: self.numbers_of(unit_id) for unit_id in unit_ids},
            {unit_id: {"model": "gpt-5.1-mini", "plan": "pro"} for unit_id in unit_ids},
            {
                unit_id: {"eval-1": {"passed": True, "score": 1.0, "label": None}}
                for unit_id in unit_ids
            },
        )

    def read_unit(self, unit_text, lenses, **kwargs):
        self.read_calls.append(unit_text.unit_id)
        self.told.append(kwargs["agent_description"])
        if unit_text.unit_id in self.fail:
            raise InsightModelError("The model returned nothing")
        return model_reading(lenses), "model"

    def embed_texts(self, texts, *, model=None, local_only=False):
        self.embedded.append((list(texts), model))
        self.embedded_locally = local_only
        return np.array([E1 for _ in texts], dtype=float), model or "hash-v1"


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name="Support bot",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


@pytest.fixture
def config(project):
    return TopicConfig.objects.create(
        project=project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        lenses=["want", {"id": "c1", "question": "Which plan?", "mode": "auto"}],
        readiness_s=600,
    )


@pytest.fixture
def refund(project):
    topic = Topic.objects.create(project=project, lens="want", name="Refund status")
    store.write_centroids(
        project, "want", 1, [{"topic_id": str(topic.pk), "vector": E1}], "hash-v1"
    )
    return topic


def _gap_over(project, unit_id):
    """FAILED_PASS_GAP_S went by since a failed pass of the unit counted."""
    cache.delete(f"topics-failed-passes:{project.pk}:{unit_id}:counted")


def _fact(project, unit_id):
    return TopicSessionFact.objects.get(project=project, unit_id=unit_id, deleted=False)


def _stored(project):
    return sorted(
        TopicSessionFact.objects.filter(project=project, deleted=False).values_list(
            "unit_id", flat=True
        )
    )


# ─── Reading, storing, sorting and billing ───────────────────────────────────
@pytest.mark.django_db
def test_units_are_read_stored_sorted_and_billed(project, config, refund, world):
    world.billing = Billing()
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert result == {
        "read": 2,
        "summarised": 2,
        "basic": 0,
        "failed": 0,
        "skipped": 0,
        "skipped_reasons": {},
        "billed_credits": 0.5,
        "paused": False,
    }
    fact = _fact(project, "s1")
    assert fact.unit == "sessions"
    assert fact.summary == "The user asked about a refund."
    assert fact.lens_readings.pop(MARK)
    assert fact.lens_readings == {
        "want": {"answer": WANT_ANSWER, "label": "Refund status"},
        "c1": {"answer": "On the pro plan", "label": "Pro"},
    }
    assert fact.outcome == "resolved"
    assert fact.sentiment == 4 and fact.feeling == "satisfied"
    assert fact.failure_present is False and fact.failure_mode == ""
    assert fact.signals == {
        "reasked": 1,
        "corrected": 0,
        "left_mid": 0,
        "asked_human": 0,
    }
    assert fact.quotes == [{"quote": "Thanks, that helps.", "turn": 2}]
    assert fact.user_id == "user-s1"
    # The unit's numbers, attributes and evals are merged into its reading.
    assert fact.metrics == {"cost_usd": 0.02, "latency_ms": 900, "tokens": 1200}
    assert fact.attrs == {"model": "gpt-5.1-mini", "plan": "pro"}
    assert fact.evals == {"eval-1": {"passed": True, "score": 1.0, "label": None}}
    assert fact.started_at == world.now - timedelta(hours=2)
    assert fact.last_seen_at == world.now - timedelta(hours=1)
    assert fact.embeddings == {"want": E1, "c1": E1}
    assert fact.embed_model == "hash-v1"
    assert fact.reading_mode == "model"
    assert fact.reads == 1
    row = TopicAssignment.objects.get(fact=fact, lens="want", deleted=False)
    assert row.topic_id == refund.pk and row.assigned_by == "centroid"
    # Each free answer is embedded as "label. answer", in one call per batch.
    ((texts, pinned),) = world.embedded
    assert texts[0] == f"Refund status. {WANT_ANSWER}" and len(texts) == 4
    assert pinned is None
    config.refresh_from_db()
    assert config.embed_model == "hash-v1" and config.reading_mode == "model"
    ((units, source_id),) = world.billing.charged
    assert units == 2 and source_id.startswith(f"topics:{project.id}:live:")


@pytest.mark.django_db(transaction=True)
def test_a_batch_is_metered_once_the_project_is_free_again(
    project, config, refund, world, monkeypatch
):
    """The usage meter is on the network, and may be slow or down: a delete, an
    edit or a trace's arrival must not wait for it. What is owed is recorded
    with the batch."""
    recorded, free = [], []

    class Meter(Billing):
        def owe_units(self, *args):
            recorded.append(connection.in_atomic_block)
            send = super().owe_units(*args)

            def sending():
                free.append(project_is_free(project))
                return send()

            return sending

    world.billing = Meter()
    result = drain.drain_units(str(project.id), ["s1"], reason="live")

    assert result["billed_credits"] == 0.25
    assert (recorded, free) == ([True], [True])


@pytest.mark.django_db
def test_the_reader_is_told_what_the_project_says_its_agent_does(
    project, config, refund, world
):
    drain.drain_units(str(project.id), ["s1"], reason="live")
    config.agent_description = "Answers questions about parcels."
    config.save(update_fields=["backfill_progress"])
    drain.drain_units(str(project.id), ["s2"], reason="live")
    assert world.told == ["", "Answers questions about parcels."]


@pytest.mark.django_db
def test_the_projects_embedding_model_is_kept(project, config, world):
    TopicConfig.objects.filter(pk=config.pk).update(embed_model="serving:minilm")
    drain.drain_units(str(project.id), ["s1"], reason="live")
    assert world.embedded[0][1] == "serving:minilm"
    assert _fact(project, "s1").embed_model == "serving:minilm"


@pytest.mark.django_db
def test_without_billing_nothing_is_charged(project, config, world):
    world.billing = Billing(applies=False)
    result = drain.drain_units(str(project.id), ["s1"], reason="live")
    assert result["read"] == 1 and result["billed_credits"] == 0.0
    assert world.billing.charged == []


@pytest.mark.django_db
def test_a_batch_read_from_the_start_again_is_charged_again(project, config, world):
    """Erased and turned on again, a project has the same sessions in its
    batches. A retry within one start keeps its id."""
    world.billing = Billing()
    began = ["2026-12-20T09:00:00+00:00", "2026-12-20T15:00:00+00:00"]
    for started_at in (*began, began[1]):
        store.erase_units(str(project.id), ["s1", "s2"])
        progress = {"started_at": started_at}
        TopicConfig.objects.filter(pk=config.pk).update(backfill_progress=progress)
        drain.drain_units(str(project.id), ["s1", "s2"], reason="backfill")

    first, again, retried = (source_id for _, source_id in world.billing.charged)
    assert first != again
    assert again == retried


@pytest.mark.django_db
def test_a_model_the_organization_may_not_use_reads_basic_and_bills_nothing(
    project, config, refund, world
):
    world.gate_denied = True
    world.billing = Billing()
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert result == {
        "read": 2,
        "summarised": 0,
        "basic": 2,
        "failed": 0,
        "skipped": 0,
        "skipped_reasons": {},
        "billed_credits": 0.0,
        "paused": False,
    }
    assert world.read_calls == []
    assert world.billing.charged == []
    fact = _fact(project, "s1")
    assert fact.reading_mode == "basic"
    assert fact.summary == "refund"
    assert fact.outcome == "unclear" and fact.sentiment is None and fact.feeling == ""
    config.refresh_from_db()
    assert config.reading_mode == "basic"


@pytest.mark.django_db
def test_a_project_out_of_credits_is_paused_before_reading(project, config, world):
    world.billing = Billing(cap=True)
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert result["paused"] is True and result["read"] == 0
    assert world.billing.paused == [str(config.pk)]
    assert world.loaded == [] and world.read_calls == []
    assert _stored(project) == []


def test_an_unknown_project_reads_nothing(db, world):
    assert drain.drain_units(str(uuid.uuid4()), ["s1"], reason="live") == {
        "read": 0,
        "summarised": 0,
        "basic": 0,
        "failed": 0,
        "skipped": 0,
        "skipped_reasons": {},
        "billed_credits": 0.0,
        "paused": False,
    }


# ─── Units with no text to read ──────────────────────────────────────────────
@pytest.mark.django_db
@pytest.mark.parametrize("gate_denied", [False, True])
def test_a_unit_with_no_text_is_skipped_with_its_reason_and_never_read(
    project, config, world, monkeypatch, gate_denied
):
    world.gate_denied = gate_denied
    world.billing = Billing()
    world.empty = {"s3"}
    world.missing = {"s4"}
    # Under a finite retention a unit with no text, which has no arrival
    # either, is counted by its own reason, not dropped as expired.
    monkeypatch.setattr(
        discover, "_retention_cutoff", lambda project_id: world.now - timedelta(days=30)
    )

    result = drain.drain_units(str(project.id), ["s1", "s3", "s4"], reason="live")

    assert result["read"] == 1
    # Skipped, not failed: the sweep's watermark moves on.
    assert result["failed"] == 0
    assert result["skipped"] == 2
    assert result["skipped_reasons"] == {"no_text": 2}
    # Neither the model nor the basic reading is given an empty transcript.
    assert world.read_calls == ([] if gate_denied else ["s1"])
    assert _stored(project) == ["s1"]
    if not gate_denied:
        ((units, _),) = world.billing.charged
        assert units == 1


@pytest.mark.django_db
def test_a_batch_waits_while_what_was_deleted_cannot_be_told(
    project, config, world, monkeypatch
):
    """The units' numbers can't be read without knowing which of their traces
    were deleted. The batch fails and is tried again: no unit is stored with
    its numbers missing, and no model is asked before that."""
    from tracer.services.analysis_retention import AnalysisSourceExpired
    from tracer.services.topics import unit_data

    def unknown(*args):
        raise AnalysisSourceExpired("Please retry.")

    world.billing = Billing()
    monkeypatch.setattr(drain, "_unit_data", UNIT_DATA)
    monkeypatch.setattr(unit_data, "metrics_for_units", unknown)
    with pytest.raises(AnalysisSourceExpired):
        drain.drain_units(str(project.id), ["s1"], reason="live")
    assert _stored(project) == []
    assert world.read_calls == [] and world.billing.charged == []

    monkeypatch.setattr(drain, "_unit_data", world.unit_data)
    drain.drain_units(str(project.id), ["s1"], reason="live")
    assert _fact(project, "s1").metrics["tokens"] == 1200


# ─── When a live unit is read ────────────────────────────────────────────────
@pytest.mark.django_db
def test_live_units_are_read_when_finished_with_new_activity(project, config, world):
    earlier = world.now - timedelta(hours=3)
    # s1 is still going: its last activity is within readiness_s.
    world.numbers["s1"] = {
        "started_at": earlier.isoformat(),
        "last_seen_at": (world.now - timedelta(minutes=1)).isoformat(),
    }
    # s2 was read as often as it may be.
    store.upsert_fact(project, "sessions", "s2", last_seen_at=earlier, reads=2)
    # s3 has nothing new since its reading.
    store.upsert_fact(project, "sessions", "s3", last_seen_at=world.now, reads=1)
    # s4 went on after it was read.
    store.upsert_fact(project, "sessions", "s4", last_seen_at=earlier, reads=1)
    result = drain.drain_units(
        str(project.id), ["s1", "s2", "s3", "s4", "s5"], reason="live"
    )
    assert world.read_calls == ["s4", "s5"]
    assert result["read"] == 2
    assert _fact(project, "s4").reads == 2


@pytest.mark.django_db
def test_a_finished_unit_without_text_is_noted_for_the_sweep(
    project, config, world, monkeypatch
):
    """It never gets a reading, so the sweep would offer it on every pass. One
    still going may have text yet."""
    ended = world.now - timedelta(hours=1)
    world.numbers["going"] = {
        "last_seen_at": (world.now - timedelta(minutes=1)).isoformat()
    }
    load = world.load
    monkeypatch.setattr(
        drain,
        "_load_units",
        lambda *args: {k: v for k, v in load(*args).items() if k == "s1"},
    )
    drain.drain_units(str(project.id), ["empty", "going", "s1"], reason="live")
    assert _stored(project) == ["s1"]
    units = ["empty", "going", "s1"]
    before = ended - timedelta(seconds=1)
    assert sweep._without_text(project.pk, units, before) == {"empty"}
    # New activity after that is offered.
    assert sweep._without_text(project.pk, units, ended) == set()


@pytest.mark.django_db
def test_a_live_unit_whose_times_name_no_zone_is_read(project, config, world):
    """The spans' reader gives UTC times without a zone: they are compared
    with the clock as UTC."""
    ended = world.now - timedelta(hours=1)
    still_going = world.now - timedelta(minutes=1)
    for unit_id, last_seen in (("s1", ended), ("s2", still_going)):
        world.numbers[unit_id] = {
            "started_at": ended.replace(tzinfo=None).isoformat(),
            "last_seen_at": last_seen.replace(tzinfo=None).isoformat(),
        }
    drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert world.read_calls == ["s1"]
    assert _fact(project, "s1").last_seen_at == ended


class SpanReader:
    """Root spans as ClickHouse hands them back: times in UTC, no zone."""

    def __init__(self, project, ended):
        self.roots = [
            SimpleNamespace(
                trace_id=str(uuid.uuid4()),
                trace_session_id=session_id,
                project_id=str(project.id),
                start_time=(end - timedelta(minutes=5)).replace(tzinfo=None),
                end_time=end.replace(tzinfo=None),
                latency_ms=100,
                cost=0.01,
                total_tokens=10,
                status="OK",
            )
            for session_id, end in ended.items()
        ]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def roots_by_session_ids(self, ids, *, project_id):
        return [root for root in self.roots if root.trace_session_id in ids]


@pytest.mark.django_db
def test_live_units_are_read_from_span_times_without_a_zone(
    project, config, world, monkeypatch
):
    """The sweep reads a unit's last activity from its spans, whose times
    come back without a zone: comparing them with the clock must work, or no
    session after the first sort is ever read."""
    still_going, finished = str(uuid.uuid4()), str(uuid.uuid4())
    ended = world.now - timedelta(hours=1)
    reader = SpanReader(
        project,
        {still_going: world.now - timedelta(minutes=1), finished: ended},
    )
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
    monkeypatch.setattr(
        "tracer.services.analysis_retention.retained_spans",
        lambda project_id, spans: list(spans),
    )

    def unit_data_of(project_id, unit, unit_ids, window):
        numbers = unit_data.metrics_for_units(project_id, unit, unit_ids, window)
        return numbers, {}, {}

    monkeypatch.setattr(drain, "_unit_data", unit_data_of)

    result = drain.drain_units(str(project.id), [still_going, finished], reason="live")

    assert result["read"] == 1 and result["failed"] == 0
    # The sweep looks again from where the one still going last began.
    assert result["waits_from"] == (world.now - timedelta(minutes=6)).isoformat()
    assert world.read_calls == [finished]
    fact = _fact(project, finished)
    assert fact.last_seen_at == ended
    assert fact.started_at == ended - timedelta(minutes=5)
    # The same session is not read again until something new happens in it.
    again = drain.drain_units(str(project.id), [finished], reason="live")
    assert again["read"] == 0 and "waits_from" not in again


@pytest.mark.django_db
def test_units_left_for_later_say_where_to_look_again(project, config, world):
    """The sweep finds a unit by when an exchange of it began. One that began
    before the pass's window closed, and was not read, is in no later window
    unless the watermark stays before it; the first of them decides."""

    def times(began, ended):
        return {
            "started_at": (world.now - timedelta(hours=5)).isoformat(),
            "last_started_at": (world.now - timedelta(minutes=began)).isoformat(),
            "last_seen_at": (world.now - timedelta(minutes=ended)).isoformat(),
        }

    world.numbers["going"] = times(12, 9)
    world.numbers["failing"] = times(40, 30)
    # Its clock is wrong: not waited for, or it would be for good.
    world.numbers["ahead"] = times(12, -600)
    world.fail = {"failing"}

    def drained(*unit_ids):
        return drain.drain_units(str(project.id), list(unit_ids), reason="live")

    both = drained("going", "failing", "ahead", "s1")
    assert both["read"] == 1 and both["failed"] == 1
    assert both["waits_from"] == world.numbers["failing"]["last_started_at"]
    going = drained("going", "ahead")
    assert going["failed"] == 0
    assert going["waits_from"] == world.numbers["going"]["last_started_at"]
    assert "waits_from" not in drained("ahead")
    # A unit whose times could not be read: nobody knows from where.
    world.fail = {"s9"}
    unknown = drained("going", "s9")
    assert unknown["failed"] == 1 and unknown["waits_from"] is None


def _model_says(monkeypatch, shortfalls, *, failed=()):
    """The reader as it is, on a model that says where each session (by its
    id) falls short, and that those in ``failed`` did."""

    def read_unit(unit_text, lenses, **kwargs):
        broke = unit_text.unit_id in failed
        reply = {
            **model_reading(lenses),
            "failure_present": broke,
            "failure_basis": "shown" if broke else "none",
            "failure_mode": "wrong policy" if broke else "none",
            "evidence": [
                {
                    "quote": "It is on its way.",
                    "supports": "failure" if broke else "summary",
                }
            ],
        }
        said = shortfalls[unit_text.unit_id]
        reply["lenses"]["short"] = {"answer": said, "label": "None"}
        monkeypatch.setattr(summarise, "chat_json", lambda *_args, **_kwargs: reply)
        return READ_UNIT(unit_text, lenses, **kwargs)

    monkeypatch.setattr(read.llm, "check_setup", lambda: None)
    monkeypatch.setattr(read, "read_unit", read_unit)


@pytest.mark.django_db
@pytest.mark.parametrize("sorted_before", [True, False], ids=["topics", "no-topics"])
def test_a_clean_session_alone_in_its_batch_is_still_counted(
    project, config, world, monkeypatch, sorted_before
):
    """With only the shortfall grouping on, a session without a shortfall has
    nothing to embed. It is placed in no topic, not left out: the shares would
    else be worked out on the broken sessions only."""
    config.lenses = ["short"]
    config.embed_model = "hash-v1"
    config.save(update_fields=["lenses", "embed_model"])
    if sorted_before:
        broke = Topic.objects.create(project=project, lens="short", name="Policy")
        store.write_centroids(
            project, "short", 1, [{"topic_id": str(broke.pk), "vector": E1}], "hash-v1"
        )

    _model_says(monkeypatch, {"clean": "none"})
    drain.drain_units(str(project.id), ["clean"], reason="live")

    placed = store.assignments(project, "short")
    assert list(placed.values_list("unit_id", "topic_id")) == [("clean", None)]


@pytest.mark.django_db
@pytest.mark.parametrize("said", ["none", "'None'.", "Agent was slow to answer"])
def test_a_session_without_a_shortfall_has_no_shortfall_answer(
    project, config, world, monkeypatch, said
):
    """'none', or a shortfall nothing backs, is no problem: kept as no
    answer, it is not embedded, sorted into a shortfall topic or, from the
    Other pool, proposed as a new one."""
    config.lenses = ["want", "short"]
    config.save(update_fields=["lenses"])
    broke = Topic.objects.create(project=project, lens="short", name="Wrong policy")
    store.write_centroids(
        project, "short", 1, [{"topic_id": str(broke.pk), "vector": E1}], "hash-v1"
    )

    shortfalls = {"clean": said, "broken": "Agent quoted the wrong policy"}
    _model_says(monkeypatch, shortfalls, failed={"broken"})

    drain.drain_units(str(project.id), ["clean", "broken"], reason="live")

    clean = _fact(project, "clean")
    assert clean.lens_readings["short"] == {"answer": "", "label": ""}
    assert "short" not in clean.embeddings and "want" in clean.embeddings
    placed = dict(
        store.assignments(project, "short").values_list("unit_id", "topic_id")
    )
    assert placed == {"clean": None, "broken": broke.pk}
    kept = store.facts(project).filter(measures.no_problem_q())
    assert list(kept.values_list("unit_id", flat=True)) == ["clean"]


@pytest.mark.django_db
def test_a_backfill_reads_without_the_readiness_wait(project, config, world):
    world.numbers["s1"] = {
        "started_at": world.now.isoformat(),
        "last_seen_at": (world.now - timedelta(minutes=1)).isoformat(),
    }
    drain.drain_units(str(project.id), ["s1"], reason="backfill")
    assert world.read_calls == ["s1"]


# ─── Failed model calls ──────────────────────────────────────────────────────
@pytest.mark.django_db
def test_three_failed_calls_in_a_row_read_the_rest_in_basic_mode(
    project, config, world
):
    world.fail = {"s1", "s2", "s3", "s4", "s5"}
    world.billing = Billing()
    result = drain.drain_units(
        str(project.id), ["s1", "s2", "s3", "s4", "s5"], reason="backfill"
    )
    assert world.read_calls == ["s1", "s2", "s3"]
    assert result == {
        "read": 5,
        "summarised": 0,
        "basic": 5,
        "failed": 0,
        "skipped": 0,
        "skipped_reasons": {},
        "billed_credits": 0.0,
        "paused": False,
    }
    assert {_fact(project, f"s{i}").reading_mode for i in range(1, 6)} == {"basic"}
    config.refresh_from_db()
    assert config.reading_mode == "basic"


@pytest.mark.django_db
def test_a_model_that_fails_for_a_moment_leaves_the_project_as_it_reads(
    project, config, world
):
    """Its pages show outcomes while most of its readings have one: three basic
    readings turn nothing. Once most are basic, it reads in basic mode."""
    drain.drain_units(
        str(project.id), [f"m{i}" for i in range(1, 8)], reason="backfill"
    )
    world.fail = {f"s{i}" for i in range(1, 20)}

    drain.drain_units(str(project.id), ["s1", "s2", "s3"], reason="backfill")
    config.refresh_from_db()
    assert {_fact(project, f"s{i}").reading_mode for i in (1, 2, 3)} == {"basic"}
    assert config.reading_mode == "model"

    drain.drain_units(
        str(project.id), [f"s{i}" for i in range(4, 9)], reason="backfill"
    )
    config.refresh_from_db()
    assert config.reading_mode == "basic"


@pytest.mark.django_db
def test_a_few_basic_readings_after_a_quiet_week_leave_it_as_it_reads(
    project, config, world
):
    """A week that holds a few units doesn't say how the project reads: the
    month does, or its newest 30 units, however old they are."""
    drain.drain_units(
        str(project.id), [f"m{i}" for i in range(1, 41)], reason="backfill"
    )
    by_model = TopicSessionFact.objects.filter(project=project, unit_id__startswith="m")
    by_model.update(started_at=world.now - timedelta(days=9))
    world.fail = {f"s{i}" for i in range(1, 20)}

    drain.drain_units(
        str(project.id), [f"s{i}" for i in range(1, 9)], reason="backfill"
    )
    config.refresh_from_db()
    assert _fact(project, "s8").reading_mode == "basic"
    assert config.reading_mode == "model"

    # Half of the newest 30 are no more than a few of the month's 55.
    drain.drain_units(
        str(project.id), [f"s{i}" for i in range(9, 16)], reason="backfill"
    )
    config.refresh_from_db()
    assert config.reading_mode == "model"

    by_model.update(started_at=world.now - timedelta(days=40))
    drain.drain_units(str(project.id), ["s16", "s17", "s18"], reason="backfill")
    config.refresh_from_db()
    assert config.reading_mode == "basic"


@pytest.mark.django_db
def test_a_success_resets_the_count_and_failed_units_wait(project, config, world):
    world.fail = {"s1", "s2", "s4", "s5"}
    result = drain.drain_units(
        str(project.id), ["s1", "s2", "s3", "s4", "s5"], reason="backfill"
    )
    assert world.read_calls == ["s1", "s2", "s3", "s4", "s5"]
    assert result["failed"] == 4 and result["summarised"] == 1 and result["basic"] == 0
    assert _stored(project) == ["s3"]
    # Not lost: each is noted, to be tried again in a while.
    assert result["noted"] == 4
    config.refresh_from_db()
    assert set(unread.noted(config.backfill_progress)) == {"s1", "s2", "s4", "s5"}


@pytest.mark.django_db
def test_a_unit_that_repeats_one_that_failed_is_tried_again_with_it(
    project, config, world
):
    """The same conversation is read once a batch, for all who had it."""
    world.says = {"s1": TEXT, "s2": TEXT}
    world.fail = {"s1"}
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert world.read_calls == ["s1"] and _stored(project) == []
    assert result["failed"] == result["noted"] == 2
    config.refresh_from_db()
    assert set(unread.noted(config.backfill_progress)) == {"s1", "s2"}

    world.fail = set()
    drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    config.refresh_from_db()
    assert _stored(project) == ["s1", "s2"]
    assert unread.noted(config.backfill_progress) == {}


@pytest.mark.django_db
def test_a_unit_that_failed_is_tried_again_further_apart_until_it_is_read(
    project, config, world
):
    world.fail = {"s1"}
    progress = {"done": 7, "total": 9, "started_at": "2026-12-01T00:00:00+00:00"}
    TopicConfig.objects.filter(pk=config.pk).update(backfill_progress=progress)
    touched = TopicConfig.objects.get(pk=config.pk).updated_at
    now = timezone.now()

    drain.drain_units(str(project.id), ["s1", "s2"], reason="backfill")
    config.refresh_from_db()
    assert _stored(project) == ["s2"]
    # The rest of the progress is kept, and the settings were not changed.
    assert {k: config.backfill_progress[k] for k in progress} == progress
    assert config.updated_at == touched
    soon = now + timedelta(minutes=6)
    assert unread.due(config, now, 50) == [] and unread.waiting(config, now) == {"s1"}
    assert unread.due(config, soon, 50) == ["s1"]

    # Tried again in vain: the next try is further off.
    drain.drain_units(str(project.id), ["s1"], reason="live")
    config.refresh_from_db()
    assert unread.noted(config.backfill_progress)["s1"]["tries"] == 2
    assert unread.due(config, soon, 50) == []
    assert unread.due(config, now + timedelta(minutes=70), 50) == ["s1"]

    # Read at last: it leaves the note.
    world.fail = set()
    result = drain.drain_units(str(project.id), ["s1"], reason="live")
    assert result["read"] == 1 and "noted" not in result
    config.refresh_from_db()
    assert _stored(project) == ["s1", "s2"]
    assert config.backfill_progress == progress


@pytest.mark.django_db
def test_a_unit_no_model_can_read_is_not_paid_for_without_end(project, config, world):
    world.fail = {"s1"}
    for _ in range(unread.TRIES):
        drain.drain_units(str(project.id), ["s1"], reason="live")
    config.refresh_from_db()
    later = timezone.now() + timedelta(days=365)
    assert unread.due(config, later, 50) == []
    # Still said to be unread.
    assert set(unread.noted(config.backfill_progress)) == {"s1"}

    # The user writing again is not held back by it, and starts it over.
    now = timezone.now()
    assert unread.waiting(config, now) == set()
    drain.drain_units(str(project.id), ["s1"], reason="live")
    config.refresh_from_db()
    assert unread.noted(config.backfill_progress)["s1"]["tries"] == 1
    assert unread.waiting(config, now) == {"s1"}


@pytest.mark.django_db
def test_a_noted_unit_with_nothing_to_read_leaves_the_note(project, config, world):
    world.fail = {"s1"}
    drain.drain_units(str(project.id), ["s1"], reason="backfill")
    world.fail, world.empty = set(), {"s1"}
    result = drain.drain_units(str(project.id), ["s1"], reason="live")
    assert result["skipped"] == 1
    config.refresh_from_db()
    assert unread.noted(config.backfill_progress) == {}


@pytest.mark.django_db
def test_what_stops_every_unit_alike_holds_the_sweep_instead(
    project, config, world, monkeypatch
):
    def no_scanner(*_args, **_kwargs):
        raise RuntimeError("Personal data can't be redacted here")

    monkeypatch.setattr(read, "read_unit", no_scanner)
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert result["failed"] == 2 and "noted" not in result
    # The first sort does not come back by itself, so there it is noted.
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="backfill")
    assert result["noted"] == 2


@pytest.mark.django_db
def test_a_full_note_says_which_units_it_could_not_take(project, config, world):
    now = timezone.now()
    first = [f"u{n}" for n in range(unread.MAX_UNITS)]
    assert unread.settle(config, failed=first, through=[], now=now) == []
    assert unread.settle(config, failed=["u0", "x"], through=[], now=now) == ["x"]
    world.fail = {"s1"}
    result = drain.drain_units(str(project.id), ["s1"], reason="live")
    assert result["failed"] == 1 and "noted" not in result
    # The one that has waited longest with no try left makes room for it.
    config.refresh_from_db()
    for minutes, spent in ((1, "u7"), (2, "u5")):
        for _ in range(unread.TRIES - 1):
            at = now + timedelta(minutes=minutes)
            unread.settle(config, failed=[spent], through=[], now=at)
    assert unread.settle(config, failed=["x"], through=[], now=now) == []
    held = unread.noted(config.backfill_progress)
    assert len(held) == unread.MAX_UNITS
    assert {"x", "u5"} <= set(held) and "u7" not in held


@pytest.mark.django_db
def test_a_unit_the_model_never_answers_on_is_read_basic_in_the_end(
    project, config, world
):
    """One such unit fails alone in its batch on every pass; the pass that
    leaves it would hold the project's watermark back for good. Passes within
    minutes of each other count once: the model may only be down."""
    unit_id = str(uuid.uuid4())
    world.fail = {unit_id}
    for _ in range(drain.PASSES_TO_BASIC - 1):
        soon = [
            drain.drain_units(str(project.id), [unit_id], reason="live")
            for _ in range(drain.PASSES_TO_BASIC + 1)
        ]
        assert {p["failed"] for p in soon} == {1} and _stored(project) == []
        _gap_over(project, unit_id)
    last = drain.drain_units(str(project.id), [unit_id], reason="live")
    assert last["failed"] == 0 and last["basic"] == 1
    assert _fact(project, unit_id).reading_mode == "basic"
    # Alone in its pass, it says nothing about how the project is read, and it
    # is embedded as the project's other units are, to be sorted beside them.
    config.refresh_from_db()
    assert config.reading_mode == "model"
    assert world.embedded_locally is False


@pytest.mark.django_db
def test_one_basic_reading_leaves_the_projects_readings_the_models(
    project, config, world, monkeypatch
):
    """The page drops outcomes and feelings for a project read basic."""
    monkeypatch.setattr(drain, "_out_of_passes", lambda *args: True)
    world.fail = {"s2"}
    result = drain.drain_units(str(project.id), ["s1", "s2"], reason="live")
    assert result["summarised"] == result["basic"] == 1
    config.refresh_from_db()
    assert config.reading_mode == "model"
    assert _fact(project, "s2").reading_mode == "basic"


@pytest.mark.django_db
def test_text_that_cannot_be_redacted_does_not_lose_the_batch(
    project, config, world, monkeypatch
):
    config.redact_pii = True
    config.save(update_fields=["redact_pii"])
    world.fail = {"s1", "s2", "s3", "s4"}

    def local_reading(text, lenses, *, redact_pii=False):
        raise PIIScrubError("no scanner")

    monkeypatch.setattr(drain.basic, "local_reading", local_reading)
    result = drain.drain_units(
        str(project.id), ["s0", "s1", "s2", "s3", "s4"], reason="live"
    )
    assert result["failed"] == 4 and result["summarised"] == 1
    assert _stored(project) == ["s0"]


@pytest.mark.django_db
@pytest.mark.parametrize("basic_only", [True, False], ids=["basic", "assisted"])
@pytest.mark.parametrize("scanner", [True, False], ids=["scanner", "no-scanner"])
def test_text_that_can_never_be_redacted_is_left_out_in_the_end(
    project, config, world, monkeypatch, basic_only, scanner
):
    """Tried for ever, one such unit would keep the watermark, and every unit
    after it, where they are. While nothing here can scan, units wait."""
    config.redact_pii, config.basic_only = True, basic_only
    config.save(update_fields=["redact_pii", "basic_only"])
    monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: scanner)
    monkeypatch.setattr(
        pii_scrubber,
        "scrub_pii_in_string",
        lambda text, **kwargs: pii_scrubber.UNSCANNABLE_VALUE,
    )

    def read_unit(unit_text, lenses, **kwargs):
        summarise._redacted(unit_text.content)

    monkeypatch.setattr(read, "read_unit", read_unit)

    def drained(*unit_ids):
        result = drain.drain_units(str(project.id), list(unit_ids), reason="live")
        return result["failed"]

    failed = []
    for _ in range(drain.PASSES_TO_BASIC + 1):
        failed.append(drained("u1"))
        _gap_over(project, "u1")
    assert failed == ([1, 1, 0, 0] if scanner else [1, 1, 1, 1])
    # It stays left out while a later one is still being tried, or the two
    # would take turns holding the watermark.
    assert drained("u1", "u2") == drained("u1", "u2") == (1 if scanner else 2)
    assert _stored(project) == []


# ─── A new grouping on a live project ────────────────────────────────────────
@pytest.mark.django_db
def test_a_new_grouping_merges_into_stored_readings(project, config, world):
    TopicConfig.objects.filter(pk=config.pk).update(embed_model="hash-v1")
    before = store.upsert_fact(
        project,
        "sessions",
        "s1",
        summary="Kept",
        lens_readings={"want": {"answer": WANT_ANSWER, "label": "Refund status"}},
        embeddings={"want": E1},
        embed_model="hash-v1",
    )
    result = drain.drain_units(
        str(project.id), ["s1", "s2"], reason="backfill", lenses=["c1"]
    )
    assert result["read"] == 1
    # Units without a reading are left to the sweep; no unit data is read.
    assert world.loaded == [("sessions", ["s1"])]
    assert world.data_calls == []
    assert _stored(project) == ["s1"]
    fact = _fact(project, "s1")
    assert fact.pk == before.pk
    assert fact.summary == "Kept"
    assert fact.lens_readings == {
        "want": {"answer": WANT_ANSWER, "label": "Refund status"},
        "c1": {"answer": "On the pro plan", "label": "Pro"},
    }
    assert fact.embeddings == {"want": E1, "c1": E1}
    # A merge is not a read.
    assert fact.reads == 1


# ─── A grouping split by an attribute ────────────────────────────────────────
PLAN_LENS = {
    "id": "plan",
    "name": "Plan",
    "question": "Which Plan is it?",
    "mode": "list",
    "labels": ["pro", "free"],
    "attribute": "plan",
}


@pytest.mark.django_db
def test_a_new_attribute_grouping_sorts_stored_units_with_no_reading(
    project, config, world
):
    TopicConfig.objects.filter(pk=config.pk).update(lenses=["want", PLAN_LENS])
    pro = Topic.objects.create(project=project, lens="plan", name="pro")
    store.upsert_fact(project, "sessions", "s1", attrs={"plan": "Pro"})
    store.upsert_fact(project, "sessions", "s2", attrs={"plan": "enterprise"})
    world.billing = Billing(cap=True)

    result = drain.drain_units(
        str(project.id), ["s1", "s2"], reason="backfill", lenses=["plan"]
    )

    assert result["read"] == 2
    assert result["paused"] is False
    # Nothing is loaded, read with a model, or charged.
    assert world.loaded == []
    assert world.read_calls == []
    assert world.billing.charged == []
    assert _fact(project, "s1").lens_readings["plan"] == {
        "answer": "Pro",
        "label": "pro",
    }
    assert _fact(project, "s2").lens_readings["plan"]["label"] == "Other"
    rows = TopicAssignment.objects.filter(project=project, lens="plan")
    placed = dict(rows.values_list("unit_id", "topic_id"))
    assert placed == {"s1": pro.pk, "s2": None}


# ─── A unit removed while it is read ─────────────────────────────────────────
def _removed_while_read(monkeypatch, world, remove):
    """``remove`` lands after the batch was read with the model and before
    anything of it is stored."""

    def embed_texts(texts, **kwargs):
        remove()
        return world.embed_texts(texts, **kwargs)

    monkeypatch.setattr(drain.embed, "embed_texts", embed_texts)


@pytest.mark.django_db
@pytest.mark.parametrize("lenses", [None, ["c1"]], ids=["whole", "new-grouping"])
@pytest.mark.parametrize(
    "remove",
    [store.tombstone_units, erasure.erase_for_request],
    ids=["expired", "erased"],
)
def test_a_unit_removed_while_it_is_read_is_not_written_back(
    project, config, refund, world, monkeypatch, remove, lenses
):
    """Retention and an erasure remove a reading without stopping the reads
    under way: the batch leaves that unit out, neither charged nor sorted,
    and keeps the rest."""
    world.billing = Billing()
    earlier = world.now - timedelta(hours=3)
    for unit_id in ("s1", "s2"):
        store.upsert_fact(
            project,
            "sessions",
            unit_id,
            last_seen_at=earlier,
            lens_readings={"want": {"answer": "Private words", "label": ""}},
        )
    _removed_while_read(monkeypatch, world, lambda: remove(str(project.id), ["s1"]))

    result = drain.drain_units(
        str(project.id), ["s1", "s2"], reason="live", lenses=lenses
    )

    assert world.read_calls == ["s1", "s2"]
    assert result["read"] == result["summarised"] == 1
    ((charged, _),) = world.billing.charged
    assert charged == 1
    assert _stored(project) == ["s2"]
    placed = store.assignments(project, "want").values_list("unit_id", flat=True)
    assert "s1" not in set(placed)


@pytest.mark.django_db
def test_an_attribute_grouping_leaves_out_a_unit_removed_since_it_was_loaded(
    project, config, world, monkeypatch
):
    TopicConfig.objects.filter(pk=config.pk).update(lenses=["want", PLAN_LENS])
    for unit_id in ("s1", "s2"):
        store.upsert_fact(project, "sessions", unit_id, attrs={"plan": "Pro"})
    only = drain.attribute_lens.only

    def removed_meanwhile(lenses):
        store.tombstone_units(str(project.id), ["s1"])
        return only(lenses)

    monkeypatch.setattr(drain.attribute_lens, "only", removed_meanwhile)

    result = drain.drain_units(
        str(project.id), ["s1", "s2"], reason="backfill", lenses=["plan"]
    )

    assert result["read"] == 1
    assert _stored(project) == ["s2"]
    placed = store.assignments(project, "plan").values_list("unit_id", flat=True)
    assert list(placed) == ["s2"]


@pytest.mark.django_db
def test_a_grouping_switched_off_is_not_sorted_any_further(project, config, world):
    TopicConfig.objects.filter(pk=config.pk).update(
        lenses=["want", {**PLAN_LENS, "enabled": False}]
    )
    store.upsert_fact(project, "sessions", "s1", attrs={"plan": "Pro"})

    result = drain.drain_units(
        str(project.id), ["s1"], reason="backfill", lenses=["plan"]
    )

    assert result["read"] == 0
    assert world.loaded == []
    assert world.read_calls == []
    assert "plan" not in _fact(project, "s1").lens_readings
    assert not TopicAssignment.objects.filter(project=project, lens="plan").exists()


@pytest.mark.django_db
def test_the_sweep_labels_an_attribute_grouping_by_the_units_value(
    project, config, world
):
    TopicConfig.objects.filter(pk=config.pk).update(lenses=["want", PLAN_LENS])
    pro = Topic.objects.create(project=project, lens="plan", name="pro")

    drain.drain_units(str(project.id), ["s3"], reason="backfill")

    # The model said "On the pro plan"; the unit stores plan "pro".
    fact = _fact(project, "s3")
    assert fact.lens_readings["plan"] == {"answer": "pro", "label": "pro"}
    assignment = TopicAssignment.objects.get(project=project, lens="plan", fact=fact)
    assert assignment.topic_id == pro.pk


# ─── Pieces ──────────────────────────────────────────────────────────────────
def test_enabled_lenses():
    custom = {"id": "c1", "question": "Which plan?", "enabled": True}
    assert drain.enabled_lenses([]) == ["want", "short", "feel"]
    assert drain.enabled_lenses(
        [{"id": "want", "enabled": False}, "short", custom, "did", "short"]
    ) == ["short", custom]


def test_a_batch_bills_under_one_id_on_a_retry():
    first = drain.batch_source_id("p1", "live", ["b", "a"])
    assert first == drain.batch_source_id("p1", "live", ["a", "b"])
    assert first != drain.batch_source_id("p1", "live", ["a"])
    assert first.startswith("topics:p1:live:")


def test_a_quote_is_placed_in_its_turn():
    reading = {
        "evidence": [
            {"quote": "Thanks, that helps."},
            {"quote": "Where is my refund?"},
            {"quote": "not in the text"},
            {"quote": "never reached"},
        ]
    }
    assert drain._quotes(reading, TEXT) == [
        {"quote": "Thanks, that helps.", "turn": 2},
        {"quote": "Where is my refund?", "turn": 1},
        {"quote": "not in the text", "turn": 0},
    ]
    assert drain._quotes({"evidence": [{"quote": "hi"}]}, "User: hi") == [
        {"quote": "hi", "turn": 1}
    ]
    assert drain._quotes({"evidence": [{"quote": "hi", "turn": 4}]}, TEXT) == [
        {"quote": "hi", "turn": 4}
    ]


@pytest.mark.parametrize("load", [drain._load_units, discover.load_units])
@pytest.mark.parametrize("unit", ["sessions", "traces"])
def test_text_to_be_redacted_is_cut_clear_of_values(monkeypatch, load, unit):
    asked = []

    def loader(_project_id, _unit_ids, **options):
        asked.append(options)
        return {}

    monkeypatch.setattr(insights_units, f"load_{unit}", loader)
    for redact_pii in (True, False):
        load("p1", unit, ["u1"], redact_pii=redact_pii)
    assert asked == [{"clear_cuts": True}, {"clear_cuts": False}]


def test_fact_fields_for_a_trace_and_a_session():
    lenses = summarise.resolve_lenses(["want"])
    unit_text = UnitText(unit_id="t1", content="User: hi")
    reading = {
        **model_reading(lenses),
        "failure_present": True,
        "failure_mode": "said done while pending",
        "broke_turn": 3,
        "sentiment": 7,
        "evidence": [{"quote": "x" * 300}] * 4,
    }
    common = {
        "numbers": None,
        "attrs": None,
        "evals": None,
        "vectors": None,
        "embed_model": "hash-v1",
        "now": timezone.now(),
    }
    trace = drain.fact_fields(
        reading, "model", unit_text, lenses, unit="traces", **common
    )
    session = drain.fact_fields(
        reading, "model", unit_text, lenses, unit="sessions", **common
    )
    # A trace is one exchange: when it broke, it broke there.
    assert trace["broke_turn"] == 1 and session["broke_turn"] == 3
    assert session["failure_mode"] == "said done while pending"
    for nothing in ("none", "None.", "ninguno", "нет", None):
        said = {**reading, "failure_present": False, "failure_mode": nothing}
        fine = drain.fact_fields(
            said, "model", unit_text, lenses, unit="sessions", **common
        )
        assert fine["failure_mode"] == ""
    assert session["sentiment"] is None
    assert len(session["quotes"]) == 3
    assert {len(q["quote"]) for q in session["quotes"]} == {drain.QUOTE_CHARS}
