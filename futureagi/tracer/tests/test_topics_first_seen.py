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
from tracer.services.topics.explore import fixfirst, trends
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
        compare="prev7",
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


def cards_of(project):
    found = changes.cards(
        project,
        "want",
        window=WINDOW,
        compare="prev7",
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
