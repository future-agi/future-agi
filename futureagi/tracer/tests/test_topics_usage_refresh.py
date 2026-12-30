"""What stored units cost, read again over all their spans
(``tracer.services.topics.usage_refresh``): the sessions Topics read before it
counted model spans come right without a model call, and their pages with
them."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext

from tfc.utils.redis_serializer import _is_pure_json
from tracer.models.topics import (
    TopicConfig,
    TopicHourCount,
    TopicHourMark,
    TopicSessionFact,
)
from tracer.services.trajectdb.span_reader import SpanUsage
from tracer.services.topics import (
    analytics,
    hour_counts,
    unit_data,
    usage_refresh,
)
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_hour_counts import another_project
from tracer.tests.test_topics_overview_2_reads import WINDOW, at, fact

pytestmark = pytest.mark.django_db

ROOTS_ONLY = {"cost_usd": 0.0, "tokens": 0, "latency_ms": 900, "turns": 2}


class Reader:
    def __init__(self):
        self.usage = {}
        self.asked = []
        self.since = []
        self.fails = False
        # The sessions no read that holds one of can end.
        self.unreadable = set()
        # When the spans of a session are of, where a read bounded by days asks.
        self.spans_at = {}
        # The most sessions a read can hold (None: any number).
        self.holds = None
        # The seconds a read takes, on the test's own clock (``clock``).
        self.takes = 0
        self.now = 1000.0

    def usage_by_session_ids(self, ids, *, project_id, since=None, deadline=None):
        self.asked.append(list(ids))
        self.since.append(since)
        self.now += self.takes
        if self.fails:
            raise RuntimeError("ClickHouse is away")
        if self.unreadable.intersection(ids) or len(ids) > (self.holds or len(ids)):
            raise RuntimeError("Memory limit exceeded")
        return {
            i: self.usage[i]
            for i in ids
            if i in self.usage
            and (since is None or self.spans_at.get(i, since) >= since)
        }


@pytest.fixture
def reader(monkeypatch):
    reading = Reader()

    @contextmanager
    def get_reader():
        yield reading

    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", get_reader)
    cache.clear()
    return reading


@pytest.fixture
def project(observe_project):
    live(observe_project)
    return observe_project


@pytest.fixture
def clock(reader, monkeypatch):
    """The job's own clock, which only a read moves (``Reader.takes``)."""
    kept = SimpleNamespace(monotonic=lambda: reader.now, time=lambda: reader.now)
    monkeypatch.setattr(usage_refresh, "time", kept)
    return reader


def metrics_of(made) -> dict:
    return TopicSessionFact.objects.get(pk=made.pk).metrics


def unread(project, n, *, days=0) -> list:
    """``n`` sessions stored without what their spans cost, newest first."""
    return [
        fact(project, None, at(days=days, hours=hour), metrics=dict(ROOTS_ONLY))
        for hour in range(n)
    ]


def costs(made) -> list:
    return [metrics_of(m)["cost_usd"] for m in made]


def priced(reader, *made) -> None:
    for m in made:
        reader.usage[m.unit_id] = SpanUsage(cost=0.1, tokens=1, failed_traces=0)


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
    # Or all at once, by the check INSTALLATION.md names.
    counted.update(no_problem=0)
    with pytest.raises(CommandError, match="counted again"):
        call_command("backfill_topic_hour_counts", "--check", stdout=StringIO())
    assert sum(counted.values_list("no_problem", flat=True)) == 3


def test_a_session_is_read_once(reader, project):
    done = {"cost_usd": 0.5, "tokens": 9, unit_data.USAGE_OF: unit_data.ALL_SPANS}
    counted = fact(project, None, at(hours=1), metrics=done)
    gone = fact(project, None, at(hours=2), metrics={**ROOTS_ONLY, "cost_usd": 0.3})

    usage_refresh.refresh(project, "sessions")
    # Looked for in its own days, then in every day.
    assert reader.asked == [[gone.unit_id]] * 2 and reader.since[1] is None
    reader.asked.clear()
    # Its spans are gone: what was read of it stays, and it is not asked again.
    assert metrics_of(gone)["cost_usd"] == 0.3
    assert metrics_of(counted) == done
    assert usage_refresh.refresh(project, "sessions") == {"read": 0, "left": False}
    assert reader.asked == []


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


def test_a_session_that_cannot_be_read_holds_no_other_back(
    reader, project, monkeypatch
):
    """The batch it is in is halved down to it, the others are read in the same
    pass, and it is passed over until half a day later."""
    monkeypatch.setattr(usage_refresh, "BATCH", 4)
    made = unread(project, 7)
    priced(reader, *made)
    bad = made[1]
    reader.unreadable = {bad.unit_id}
    TopicHourMark.objects.all().delete()

    assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 6, "left": 0}
    assert costs(made) == [0.1, 0.0, *[0.1] * 5]
    # Its hour is counted again all the same.
    assert TopicHourMark.objects.filter(
        project=project, hour=bad.started_at.replace(minute=0, second=0, microsecond=0)
    ).exists()

    reader.asked.clear()
    assert usage_refresh.refresh(project, "sessions") == {"read": 0, "left": False}
    assert reader.asked == []
    reader.unreadable = set()
    later = time.time() + usage_refresh.PASSED_S + 1
    monkeypatch.setattr(
        usage_refresh,
        "time",
        SimpleNamespace(monotonic=time.monotonic, time=lambda: later),
    )
    assert usage_refresh.refresh(project, "sessions") == {"read": 1, "left": False}
    assert costs([bad]) == [0.1]


def test_many_that_cannot_be_read_are_passed_over_a_few_at_a_time(
    reader, project, monkeypatch
):
    """Three in a row end the project's turn; the next goes on after them."""
    monkeypatch.setattr(usage_refresh, "BATCH", 1)
    made = unread(project, 5)
    priced(reader, *made)
    reader.unreadable = {m.unit_id for m in made[:4]}
    assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 0, "left": 1}
    assert costs(made) == [0.0] * 5
    assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 1, "left": 0}
    assert costs(made) == [0.0] * 4 + [0.1]


def test_while_clickhouse_is_away_no_session_is_passed_over(
    reader, project, monkeypatch
):
    monkeypatch.setattr(usage_refresh, "BATCH", 2)
    made = unread(project, 4)
    priced(reader, *made)
    reader.fails = True
    for _ in range(5):
        assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 0, "left": 1}
    reader.fails = False
    reader.asked.clear()
    assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 4, "left": 0}
    ids = [m.unit_id for m in made]
    assert reader.asked == [ids[:2], ids[2:]]


def test_a_read_the_end_of_the_turn_cut_short_is_begun_again(
    clock, project, monkeypatch
):
    """With less time than a whole read it says nothing of its sessions: the
    next pass begins with the same batch."""
    monkeypatch.setattr(usage_refresh, "BATCH", 2)
    made = unread(project, 4)
    priced(clock, *made)
    ids = [m.unit_id for m in made]
    clock.unreadable = {ids[2]}
    clock.takes = 20
    until = clock.now + 30
    assert usage_refresh.refresh(project, "sessions", until=until) == {
        "read": 2,
        "left": True,
    }
    assert clock.asked == [ids[:2], ids[2:]]
    clock.unreadable = set()
    clock.asked.clear()
    assert usage_refresh.refresh(project, "sessions", until=clock.now + 30) == {
        "read": 2,
        "left": False,
    }
    assert clock.asked == [ids[2:]]


def test_a_pass_goes_on_where_the_last_one_stopped(clock, project, monkeypatch):
    """What was read is not walked past again for every pass and batch. What was
    stored since is newer than where a pass goes on: it is looked for before
    the project is taken as read through."""
    monkeypatch.setattr(usage_refresh, "BATCH", 2)
    # They start at the same moment, so a batch ends in the middle of them.
    made = [fact(project, None, at(hours=1), metrics=dict(ROOTS_ONLY)) for _ in "12345"]
    priced(clock, *made)
    clock.takes = usage_refresh.READ_MS / 1000
    assert usage_refresh.refresh_all(20) == {"projects": 1, "read": 2, "left": 1}
    # Where it stopped is kept as any worker's cache reads it.
    assert _is_pure_json(cache.get(f"{usage_refresh.PLACE_PREFIX}:{project.pk}"))
    newer = fact(project, None, at(), metrics=dict(ROOTS_ONLY))
    priced(clock, newer)
    clock.takes = 0

    with CaptureQueriesContext(connection) as asked:
        assert usage_refresh.refresh_all(30) == {"projects": 1, "read": 4, "left": 0}

    assert sorted(i for ids in clock.asked for i in ids) == sorted(
        m.unit_id for m in [*made, newer]
    )
    assert clock.asked[-1] == [newer.unit_id]
    assert costs([*made, newer]) == [0.1] * 6
    picks = [
        q["sql"] for q in asked if "usage_of" in q["sql"] and "LIMIT 2" in q["sql"]
    ]
    # Two that go on, the end, the newest once more, and the end again.
    bound = '"tracer_topic_session_fact"."started_at" <= '
    assert [bound in sql for sql in picks] == [True, True, True, False, True]


def test_a_batch_grows_while_its_reads_are_quick(clock, project, monkeypatch):
    """A size that failed is not tried again in the pass, and what a pass could
    read is where the next begins."""
    monkeypatch.setattr(usage_refresh, "BATCH", 4)
    # The three passes below read 12, 4 and 8.
    made = unread(project, 12 + 4 + 8)
    priced(clock, *made)

    def sizes(**kwargs):
        clock.asked.clear()
        usage_refresh.refresh(project, "sessions", **kwargs)
        return [len(ids) for ids in clock.asked]

    clock.holds = 2
    clock.takes = 5
    # The read of one after the failed one is of no session: whether ClickHouse
    # answers at all.
    assert sizes(until=clock.now + 40)[:5] == [4, 1, 2, 2, 2]
    # Reads that take long stay the size they are.
    clock.takes = usage_refresh.READ_MS / 1000
    assert sizes(until=clock.now + 2 * clock.takes) == [2, 2]
    clock.holds, clock.takes = None, 0
    assert sizes() == [2, 4, 2]
    assert costs(made) == [0.1] * len(made)


def test_projects_take_turns_the_one_tried_longest_ago_first(
    clock, project, monkeypatch
):
    """One whose reads take all of a pass, or never end, comes after the others
    in the next: each gets the time of a whole read."""
    monkeypatch.setattr(usage_refresh, "BATCH", 1)
    slow = unread(project, 6)
    priced(clock, *slow)
    neighbour = another_project(project, "Neighbour")
    live(neighbour)
    theirs = unread(neighbour, 1)
    priced(clock, *theirs)
    clock.takes = 25
    # Its share of 40 seconds would be 20: too short for a read that takes 25.
    assert usage_refresh.refresh_all(40) == {"projects": 2, "read": 2, "left": 2}
    assert costs(slow) == [0.1, 0.1, *[0.0] * 4] and costs(theirs) == [0.0]
    clock.asked.clear()
    assert usage_refresh.refresh_all(40)["projects"] == 2
    assert clock.asked[0] == [theirs[0].unit_id]
    assert costs(theirs) == [0.1]


def test_the_pages_are_told_once_when_the_project_is_read_through(
    clock, project, monkeypatch
):
    """Told after every pass, a large project's pages were built again from
    nothing every five minutes until its last session was read."""
    monkeypatch.setattr(usage_refresh, "BATCH", 1)
    priced(clock, *unread(project, 2))
    told = TopicConfig.objects.filter(project=project).values_list(
        "updated_at", flat=True
    )
    before = told.get()
    stamp = analytics.lens_stamp(project, "want")
    clock.takes = usage_refresh.READ_MS / 1000

    for _ in range(2):
        assert usage_refresh.refresh_all(20) == {"projects": 1, "read": 1, "left": 1}
        assert told.get() == before
    assert analytics.lens_stamp(project, "want") == stamp
    # Nothing is left for the last pass but to say so, once.
    assert usage_refresh.refresh_all(20) == {"projects": 1, "read": 0, "left": 0}
    after = told.get()
    assert after > before
    assert usage_refresh.refresh(project, "sessions") == {"read": 0, "left": False}
    assert told.get() == after


def test_only_the_days_its_sessions_are_of_are_read(reader, project):
    made = unread(project, 3)
    priced(reader, *made)
    usage_refresh.refresh(project, "sessions")
    assert reader.since == [made[-1].started_at - unit_data.USAGE_SLACK]


def test_a_session_stored_with_a_later_start_keeps_no_wrong_cost(reader, project):
    """Its spans are of days before the start stored with it: it is not taken
    for one whose spans are gone, which would never be asked for again."""
    late, usual = unread(project, 2)
    priced(reader, late, usual)
    reader.spans_at[late.unit_id] = at(days=5)
    assert usage_refresh.refresh(project, "sessions") == {"read": 2, "left": False}
    assert costs([late, usual]) == [0.1, 0.1]
    assert reader.asked == [[late.unit_id, usual.unit_id], [late.unit_id]]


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
