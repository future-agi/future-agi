"""When a topic was first seen (``tracer.services.topics.first_seen``): when its
first session started, not when Topics stored it. Turning Topics on today over
a month of sessions makes nothing new."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tracer.models.topics import TopicAssignment, TopicConfig, TopicStatus
from tracer.services.topics import (
    analytics,
    changes,
    first_seen,
    hour_counts,
    store,
    topic_detail,
)
from tracer.services.topics.explore import fixfirst, moved, trends
from tracer.services.why.collectors import traffic
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_overview_2_reads import NOW, WINDOW, at, fact

pytestmark = pytest.mark.django_db


@pytest.fixture
def project(observe_project):
    live(observe_project)
    return observe_project


def sessions(project, owner, days, *, each=1, **fields):
    """``each`` sessions of ``owner`` on each of ``days`` ago."""
    return [
        fact(project, owner, at(days=day, hours=1), **fields)
        for day in days
        for _ in range(each)
    ]


def rows(project, lens="want", **kwargs):
    found = analytics.topic_rows(
        project,
        lens,
        window=kwargs.pop("window", WINDOW),
        compare=kwargs.pop("compare", "prev7"),
        measure_id="resolution_rate",
        unit_ids=None,
        **kwargs,
    )
    return {row["name"]: row for row in found}


def trends_of(project):
    out = trends.compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    return out, {item["name"]: item for item in out["items"]}


def cards_of(project, lens="want", window=WINDOW, compare="prev7"):
    found = changes.cards(
        project,
        lens,
        window=window,
        compare=compare,
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )
    return found["cards"]


def test_turning_topics_on_over_a_month_of_sessions_makes_nothing_new(project):
    # Stored now, as the first sort stores every topic it finds.
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    login = topic(project, "Log in", first_seen_at=NOW)
    sessions(project, refunds, range(24), each=3, outcome="unresolved")
    sessions(project, login, range(20), each=2)

    found = rows(project)
    for row, first in ((found["Refunds"], 23), (found["Log in"], 19)):
        assert "new" not in row["chips"]
        assert row["first_seen_at"] == at(days=first, hours=1).isoformat()

    out, items = trends_of(project)
    assert out["extra"]["counts"]["new"] == 0
    assert items["Refunds"]["is_new"] is False
    assert items["Refunds"]["first_seen_at"] == at(days=23, hours=1).isoformat()

    assert "new" not in [card["kind"] for card in cards_of(project)]

    fix = fixfirst.gather_live(
        project, analytics._config(project), "want", WINDOW, "prev7", None
    )
    assert all("new" not in row["chips"] for row in fix["rows"])

    page = topic_detail.detail(
        project,
        refunds,
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    assert page["topic"]["first_seen_at"].startswith(
        at(days=23, hours=1).date().isoformat()
    )


def test_a_kind_of_request_that_began_this_week_is_new(project):
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    gift = topic(project, "Gift cards", first_seen_at=NOW)
    sessions(project, refunds, range(24))
    sessions(project, gift, [2, 1, 0], each=12)

    row = rows(project)["Gift cards"]
    assert row["chips"] == ["new"]
    assert row["first_seen_at"] == at(days=2, hours=1).isoformat()
    out, items = trends_of(project)
    assert items["Gift cards"]["kind"] == "new"
    assert out["extra"]["counts"]["new"] == 1
    (card,) = [card for card in cards_of(project) if card["kind"] == "new"]
    assert card["tooltip"].startswith("First seen Dec 14.")


@pytest.mark.parametrize(
    "days, said",
    [
        (6, "No earlier week to compare with"),
        (10, "Too little of last week to compare with"),
    ],
)
def test_nothing_is_new_in_a_project_that_only_just_began(project, days, said):
    """Its sessions begin in the window, or a few days before it: that a topic
    was not there earlier says nothing yet."""
    sessions(project, topic(project, "Refunds", first_seen_at=NOW), range(days))
    late = topic(project, "Gift cards", first_seen_at=NOW)
    sessions(project, late, [1, 0], each=15)
    assert "new" not in rows(project)["Gift cards"]["chips"]
    out, items = trends_of(project)
    assert out["extra"]["counts"]["new"] == 0
    # Nor is it back: its first session is of this week.
    item = items["Gift cards"]
    assert (item["last_week"], item["this_week"]) == (0, 30)
    assert item["kind"] == "steady" and item["pct_change"] is None
    assert not item["is_new"] and not item["rising_bad"]
    assert out["extra"]["counts"]["growing"] == 0
    assert out["answer"]["text"] == said


@pytest.mark.parametrize(
    "first_seen, kind, said",
    [
        (at(days=40), "grow", "Gift cards is back"),
        (at(days=2), "steady", "Too little of last week to compare with"),
        (None, "steady", "Too little of last week to compare with"),
    ],
)
def test_a_topic_is_back_only_when_it_was_there_before(first_seen, kind, said):
    """With too little of last week held, a topic with no session in it is back
    when it was first seen before this week, and nothing is said of one that
    was not, or whose first session is not known."""
    out = trends.shape_trends(
        {"gift": [0] * 12 + [15, 15], "refunds": [0] * 4 + [1] * 10},
        {
            "gift": {"name": "Gift cards", "first_seen_at": first_seen},
            "refunds": {"name": "Refunds", "first_seen_at": at(days=10)},
        },
        [],
        "short",
        "Where AI falls short",
        new_since=WINDOW[0],
        comparable=False,
    )
    item = next(i for i in out["items"] if i["topic_id"] == "gift")
    assert item["kind"] == kind and item["rising_bad"] is (kind == "grow")
    assert out["answer"]["text"] == said


def test_a_topic_as_busy_as_ever_does_not_grow_out_of_a_part_of_last_week(project):
    """Ten days of sessions hold three of last week: the same number every day
    is more than twice as many this week. One with fewer than in those three
    days faded all the same."""
    sessions(project, topic(project, "Refunds", first_seen_at=NOW), range(10), each=12)
    parcel = topic(project, "Lost parcel", first_seen_at=NOW)
    sessions(project, parcel, [8], each=40)
    sessions(project, parcel, [1], each=5)
    out, items = trends_of(project)
    refunds, parcel_row = items["Refunds"], items["Lost parcel"]
    assert (refunds["last_week"], refunds["this_week"]) == (36, 84)
    assert refunds["kind"] == "steady" and refunds["pct_change"] is None
    assert parcel_row["kind"] == "fade" and parcel_row["pct_change"] is None
    assert out["extra"]["counts"]["growing"] == 0
    assert out["answer"]["text"] == "Lost parcel fading"


MONTH = (NOW - timedelta(days=30), NOW)


@pytest.mark.parametrize(
    "window, days, before, now",
    [
        # Three of the 7 days before, and ten of the 30: what turning Topics on
        # over a month of sessions holds of them ten days later.
        (WINDOW, 10, 36, 84),
        (MONTH, 40, 120, 360),
    ],
)
def test_no_page_calls_it_growth_against_a_part_of_the_period_before(
    project, window, days, before, now
):
    """The same number every day, in a period of which too little is held to
    say what it held: no page says the topic grew."""
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    broke = topic(project, "Said done", lens="short", first_seen_at=NOW)
    sessions(project, refunds, range(days), each=12, short=broke)

    for owner in (refunds, broke):
        row = rows(project, owner.lens, window=window)[owner.name]
        assert row["sessions"] == now
        assert not {"grew", "new"} & set(row["chips"])
        # Nor a card for its growth, or on Where AI falls short a drop.
        kinds = {c["kind"] for c in cards_of(project, owner.lens, window=window)}
        assert not {"grew", "new", "regression"} & kinds
        page = topic_detail.detail(
            project,
            owner,
            window=window,
            compare="prev7",
            measure_id="ended_badly" if owner is broke else "resolution_rate",
            unit_ids=None,
        )
        strip = {cell["id"]: cell for cell in page["metrics"]}
        assert (strip["sessions"]["previous"], strip["sessions"]["value"]) == (
            before,
            now,
        )
        assert strip["sessions"]["delta"] is None
        assert strip["sessions"]["significant"] is False
    # The goal it is given is no level it had.
    assert page["count_goal"]["now"] == 12 and page["count_goal"]["previous"] is None
    assert page["count_goal"]["why"].startswith("a starting goal")


@pytest.mark.parametrize("each, chips, card", [(12, [], None), (30, ["grew"], "grew")])
def test_a_baseline_set_against_the_days_it_holds_tells_growth(
    project, each, chips, card
):
    """A week against the 30 days before it, of which nine are held: the list,
    its cards and the topic's page all set it against those nine."""
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    sessions(project, refunds, range(7), each=each)
    sessions(project, refunds, range(7, 16), each=12)
    assert rows(project, compare="prev30")["Refunds"]["chips"] == chips
    kinds = [c["kind"] for c in cards_of(project, compare="prev30")]
    assert kinds == ([card] if card else [])
    page = topic_detail.detail(
        project,
        refunds,
        window=WINDOW,
        compare="prev30",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    cell = next(cell for cell in page["metrics"] if cell["id"] == "sessions")
    assert cell["previous"] == 84
    assert cell["delta"] == pytest.approx(each / 12 - 1)


def test_a_page_stands_when_the_held_days_cannot_be_read(project, monkeypatch):
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    sessions(project, refunds, range(16), each=12)

    def unread(*args):
        raise RuntimeError("the facts cannot be read")

    monkeypatch.setattr(analytics, "_held_scale", unread)
    page = topic_detail.detail(
        project,
        refunds,
        window=WINDOW,
        compare="prev30",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    cell = next(cell for cell in page["metrics"] if cell["id"] == "sessions")
    # Set against all 30 days, of which it knows only a part is held.
    assert (cell["previous"], cell["value"]) == (25, 84)
    assert cell["delta"] is None


@pytest.mark.parametrize(
    "held, compared, told",
    [
        # A week, all but an eighth of it, and less.
        (timedelta(days=7), {}, True),
        (timedelta(days=6, hours=3), {}, True),
        (timedelta(days=6, hours=2), {}, False),
        # Ten days are more than a week, and a third of a month.
        (timedelta(days=10), {"start": NOW - timedelta(days=30)}, False),
        (timedelta(days=27), {"start": NOW - timedelta(days=30)}, True),
        # Set against the days it holds: a week or so of them.
        (timedelta(days=7, hours=1), {"days_with_data": 8}, True),
        (timedelta(days=1, hours=1), {"days_with_data": 2}, False),
        (timedelta(days=1, hours=23), {"days_with_data": 2}, False),
        # The lens began after the period, and no period at all.
        (timedelta(days=-1), {}, False),
        (timedelta(days=60), {"start": None, "end": None}, False),
    ],
)
def test_growth_takes_the_period_before(held, compared, told):
    seen = first_seen.Seen(history=NOW - held)
    week = {"start": NOW - timedelta(days=7), "end": NOW}
    assert seen.tells_growth({**week, **compared}) is told
    assert first_seen.Seen().tells_growth(week) is False


def test_two_weeks_of_whole_days_are_enough_to_call_something_new(project):
    """Fourteen days' sessions, read partway through a day: they start some
    hours into the week before the window."""
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    sessions(project, refunds, range(13))
    fact(project, refunds, at(days=13, hours=9))
    gift = topic(project, "Gift cards", first_seen_at=NOW)
    sessions(project, gift, [1, 0], each=15)
    assert rows(project)["Gift cards"]["chips"] == ["new"]


def test_a_day_needs_a_day_before_it(project):
    sessions(project, topic(project, "Refunds", first_seen_at=NOW), range(4))
    gift = topic(project, "Gift cards", first_seen_at=NOW)
    fact(project, gift, at(hours=2))
    day = (NOW - timedelta(days=1), NOW)
    assert rows(project, window=day)["Gift cards"]["chips"] == ["new"]


def test_a_topic_quiet_last_week_is_back_not_new(project):
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    parcel = topic(project, "Lost parcel", first_seen_at=NOW)
    sessions(project, refunds, range(24))
    sessions(project, parcel, [20])
    sessions(project, parcel, [2, 1], each=12)
    out, items = trends_of(project)
    item = items["Lost parcel"]
    assert (item["last_week"], item["this_week"]) == (0, 24)
    assert item["kind"] == "grow" and item["pct_change"] is None
    assert out["answer"]["text"] == "Lost parcel is back"
    # Nor does What moved, beside it, call its step one.
    steps = moved.compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )["items"]
    step = next(step for step in steps if step["name"] == "Lost parcel")
    assert step["is_new"] is False and step["before"] is None


def test_a_topic_takes_the_days_of_one_merged_into_it(project):
    billing = topic(project, "Billing", first_seen_at=NOW)
    old = topic(
        project,
        "Old billing",
        status=TopicStatus.MERGED,
        merged_into=billing,
        first_seen_at=NOW,
    )
    sessions(project, billing, [1, 0])
    sessions(project, old, [22])
    assert rows(project)["Billing"]["first_seen_at"] == at(days=22, hours=1).isoformat()


def test_a_topic_keeps_its_day_once_its_first_sessions_are_removed(project):
    """What it was stored with stands: it is no newer than that."""
    refunds = topic(project, "Refunds", first_seen_at=at(days=40))
    empty = topic(project, "Gift cards", first_seen_at=at(days=9))
    gone = sessions(project, refunds, [35, 2])
    store.tombstone_units(str(project.id), [gone[0].unit_id])
    seen = first_seen.read(project, "want", [refunds.id, empty.id])
    assert seen.of(refunds.id) == at(days=40)
    assert seen.of(empty.id) == at(days=9)


def test_a_sub_topic_was_first_seen_with_its_first_session_too(project):
    refunds = topic(project, "Refunds", first_seen_at=NOW)
    partial = topic(project, "Partial refunds", parent=refunds, first_seen_at=NOW)
    fact(project, refunds, at(days=25))
    fact(project, refunds, at(days=20), sub=partial)
    fact(project, refunds, at(days=1), sub=partial)
    hour_counts.roll_up(project.id)
    found = rows(project, topic_ids=[str(partial.id)])["Partial refunds"]
    assert found["first_seen_at"] == at(days=20).replace(minute=0, second=0).isoformat()
    assert "new" not in found["chips"]


def test_one_statement_reads_every_topic(project):
    ids = [topic(project, f"Topic {n}", first_seen_at=NOW).id for n in range(12)]
    with CaptureQueriesContext(connection) as queries:
        first_seen.read(project, "want", ids)
    assert len(queries) == 1
    # Each topic's own is one probe of the index on its sessions by start.
    sql = queries[0]["sql"]
    assert TopicAssignment._meta.db_table in sql
    assert "tracer_topic_session_fact" not in sql


def test_a_topic_added_over_old_sessions_brought_no_new_traffic(project):
    """The change explanations: a person's new topic takes sessions that go
    back weeks, and is no new kind of request."""
    TopicConfig.objects.filter(project=project).update(enabled_at=at(days=28))
    added = topic(project, "Refunds", origin="user", first_seen_at=at(days=1))
    fresh = topic(project, "Gift cards", first_seen_at=at(days=1))
    sessions(project, added, [20, 2])
    sessions(project, fresh, [3])
    _, events = traffic.collect(project, *WINDOW, run=None)
    new = [event for event in events if event["diff"]["new"]]
    assert [(event["label"], event["at"]) for event in new] == [
        ("Gift cards", at(days=3, hours=1))
    ]
