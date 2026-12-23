"""What stored units cost, read again over all their spans
(``tracer.services.topics.usage_refresh``): the sessions Topics read before it
counted model spans come right without a model call, and their pages with
them."""

from __future__ import annotations

import threading
from contextlib import contextmanager

import pytest
from django.core.cache import cache
from django.db import connections, transaction

from tracer.models.topics import (
    TopicConfig,
    TopicHourCount,
    TopicHourMark,
    TopicSessionFact,
)
from tracer.services.clickhouse.v2.span_reader import SpanUsage
from tracer.services.topics import (
    analytics,
    hour_counts,
    unit_data,
    usage_refresh,
)
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_overview_2_reads import WINDOW, at, fact

pytestmark = pytest.mark.django_db

ROOTS_ONLY = {"cost_usd": 0.0, "tokens": 0, "latency_ms": 900, "turns": 2}


class Reader:
    def __init__(self):
        self.usage = {}
        self.asked = []
        self.fails = False

    def usage_by_session_ids(self, ids, *, project_id, deadline=None):
        self.asked.append(list(ids))
        if self.fails:
            raise RuntimeError("ClickHouse is away")
        return {i: self.usage[i] for i in ids if i in self.usage}


@pytest.fixture
def reader(monkeypatch):
    reading = Reader()

    @contextmanager
    def get_reader():
        yield reading

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", get_reader)
    cache.clear()
    return reading


@pytest.fixture
def project(observe_project):
    live(observe_project)
    return observe_project


def metrics_of(made) -> dict:
    return TopicSessionFact.objects.get(pk=made.pk).metrics


def test_a_stored_session_gets_what_all_its_spans_cost(reader, project):
    refunds = topic(project, "Refunds", first_seen_at=at(days=30))
    read = [
        fact(project, refunds, at(hours=n), metrics=dict(ROOTS_ONLY)) for n in (1, 2)
    ]
    reader.usage = {
        read[0].unit_id: SpanUsage(cost=0.02, tokens=1500, failed_traces=0),
        read[1].unit_id: SpanUsage(cost=None, tokens=40, failed_traces=0),
    }
    before = TopicConfig.objects.get(project=project).updated_at
    TopicHourMark.objects.all().delete()

    assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 2, "left": 0}

    first, second = (metrics_of(made) for made in read)
    assert (first["cost_usd"], first["tokens"]) == (0.02, 1500)
    assert (second["cost_usd"], second["tokens"]) == (None, 40)
    # Its other numbers stay as they were read.
    assert first["latency_ms"] == 900 and first["turns"] == 2
    row = analytics.topic_rows(
        project,
        "want",
        window=WINDOW,
        compare="none",
        measure_id="cost_per_session",
        unit_ids=None,
    )[0]
    assert row["cost"]["per_session_usd"] == pytest.approx(0.02)
    # The hours are counted again, and the pages' kept copies left behind.
    assert TopicHourMark.objects.filter(project=project, lens="want").exists()
    assert TopicConfig.objects.get(project=project).updated_at > before


def test_hours_counted_by_an_older_rule_are_counted_again(reader, project):
    """Hours counted before 'none' was an answer of no problem held 2 such
    sessions of 640, and no trigger marks an hour whose sessions stay as they
    are: these cost what they did, so only the rule has changed."""
    metrics = {"cost_usd": 0.1, "tokens": 7, "error_count": 0}
    made = [
        fact(
            project,
            None,
            at(hours=n),
            metrics=dict(metrics),
            lens_readings={"short": {"answer": "none", "label": ""}},
        )
        for n in (1, 2, 3)
    ]
    reader.usage = {
        m.unit_id: SpanUsage(cost=0.1, tokens=7, failed_traces=0) for m in made
    }
    assert hour_counts.roll_up(project.id)["left"] is None
    counted = TopicHourCount.objects.filter(project=project, lens="")
    counted.update(no_problem=0)

    assert usage_refresh.refresh_all(30)["read"] == 3
    assert hour_counts.roll_up(project.id)["left"] is None

    assert sum(counted.values_list("no_problem", flat=True)) == 3


def test_a_session_is_read_once(reader, project):
    done = {"cost_usd": 0.5, "tokens": 9, unit_data.USAGE_OF: unit_data.ALL_SPANS}
    counted = fact(project, None, at(hours=1), metrics=done)
    gone = fact(project, None, at(hours=2), metrics={**ROOTS_ONLY, "cost_usd": 0.3})

    usage_refresh.refresh(project, "sessions")
    assert reader.asked == [[gone.unit_id]]
    # Its spans are gone: what was read of it stays, and it is not asked again.
    assert metrics_of(gone)["cost_usd"] == 0.3
    assert metrics_of(counted) == done
    assert usage_refresh.refresh(project, "sessions") == {"read": 0, "left": False}
    assert len(reader.asked) == 1


def test_a_failed_read_leaves_the_sessions_for_the_next_pass(reader, project):
    made = fact(project, None, at(hours=1), metrics=dict(ROOTS_ONLY))
    reader.fails = True
    assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 0, "left": 1}
    assert metrics_of(made) == ROOTS_ONLY

    reader.fails = False
    reader.usage = {made.unit_id: SpanUsage(cost=0.1, tokens=7, failed_traces=0)}
    assert usage_refresh.refresh_all(30)["read"] == 1
    assert metrics_of(made)["cost_usd"] == 0.1
    # Nothing left: the project is not looked through again today.
    assert usage_refresh.refresh_all(30) == {"projects": 0, "read": 0, "left": 0}


def test_sessions_are_read_a_batch_at_a_time_newest_first(reader, project, monkeypatch):
    monkeypatch.setattr(usage_refresh, "BATCH", 2)
    made = [
        fact(project, None, at(hours=n), metrics=dict(ROOTS_ONLY)) for n in range(5)
    ]
    reader.usage = {
        m.unit_id: SpanUsage(cost=0.1, tokens=1, failed_traces=0) for m in made
    }
    assert usage_refresh.refresh(project, "sessions") == {"read": 5, "left": False}
    ids = [m.unit_id for m in made]
    assert reader.asked == [ids[:2], ids[2:4], ids[4:]]
    # Out of time, nothing is begun and the project is not taken as done.
    fact(project, None, at(hours=9), metrics=dict(ROOTS_ONLY))
    assert usage_refresh.refresh_all(0) == {"projects": 1, "read": 0, "left": 1}
    assert len(reader.asked) == 3


def test_a_project_with_topics_off_is_left_alone(reader, project):
    fact(project, None, at(hours=1), metrics=dict(ROOTS_ONLY))
    TopicConfig.objects.filter(project=project).update(enabled=False)
    assert usage_refresh.refresh_all(30) == {"projects": 0, "read": 0, "left": 0}
    assert reader.asked == []


@pytest.mark.django_db(transaction=True)
def test_a_session_being_read_again_is_not_waited_for(reader, project):
    held = fact(project, None, at(hours=1), metrics=dict(ROOTS_ONLY))
    free = fact(project, None, at(hours=2), metrics=dict(ROOTS_ONLY))
    used = SpanUsage(cost=0.1, tokens=1, failed_traces=0)
    reader.usage = {held.unit_id: used, free.unit_id: used}
    locked, done = threading.Event(), threading.Event()

    def writer():
        try:
            with transaction.atomic():
                TopicSessionFact.objects.select_for_update().get(pk=held.pk)
                locked.set()
                done.wait(20)
        finally:
            connections.close_all()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert locked.wait(20)
        assert usage_refresh.refresh(project, "sessions") == {"read": 1, "left": True}
    finally:
        done.set()
        thread.join(20)
    assert unit_data.USAGE_OF in metrics_of(free)
    assert unit_data.USAGE_OF not in metrics_of(held)


@pytest.mark.django_db(transaction=True)
def test_the_schedule_runs_the_read(reader, project):
    from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
    from tracer.tasks.topic_usage import PASS_SECONDS, read_topic_usage

    (schedule,) = (s for s in TRACER_SCHEDULES if s.schedule_id == "read-topic-usage")
    assert schedule.activity_name == "read_topic_usage"
    assert PASS_SECONDS < schedule.interval_seconds
    fact(project, None, at(hours=1), metrics=dict(ROOTS_ONLY))
    assert read_topic_usage() == {"projects": 1, "read": 1, "left": 0}
