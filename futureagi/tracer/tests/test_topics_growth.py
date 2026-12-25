"""Whether a topic grew (``tracer.services.topics.growth``): one rule, against
all sessions of the same scope, on every page that says it."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tracer.services.topics import growth, map_read, topic_detail
from tracer.services.topics.explore import moved
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_first_seen import cards_of, rows, sessions, trends_of
from tracer.tests.test_topics_overview_2_reads import WINDOW


@pytest.mark.parametrize(
    "now, before, all_now, all_before, kind",
    [
        # Steady traffic: the topic's own change, 30% either way.
        (39, 30, 200, 200, growth.GROWN),
        (38, 30, 200, 200, growth.STEADY),
        (70, 100, 200, 200, growth.FADING),
        (71, 100, 200, 200, growth.STEADY),
        # Up 65% with everything else: no larger a part of it than before.
        (66, 40, 330, 200, growth.STEADY),
        (90, 40, 330, 200, growth.GROWN),
        # As busy as last week, or a little busier, while everything else rose:
        # a smaller part of them, and not fading beside its own count.
        (40, 40, 330, 200, growth.STEADY),
        (43, 40, 330, 200, growth.STEADY),
        (38, 40, 330, 200, growth.FADING),
        # Down 55% while everything is down 73%: a larger part, and no growth.
        (45, 100, 270, 1000, growth.STEADY),
        (110, 100, 270, 1000, growth.GROWN),
        # A change that reads 0% is neither.
        (1004, 1000, 270, 1000, growth.STEADY),
        (996, 1000, 1650, 1000, growth.STEADY),
        # Too few before to say, and nothing to set it against.
        (200, 29, 200, 200, growth.FEW),
        (0, 0, 200, 200, growth.FEW),
        (40, 40, 0, 0, growth.STEADY),
    ],
)
def test_a_topic_grows_against_all_sessions(now, before, all_now, all_before, kind):
    assert growth.kind(now, before, all_now, all_before) == kind


def test_more_than_in_a_part_of_the_week_before_is_no_growth():
    assert growth.kind(90, 40, 200, 200, whole=False) == growth.STEADY
    assert growth.kind(20, 40, 200, 200, whole=False) == growth.FADING


def test_a_topics_own_change_is_over_periods_of_the_same_length():
    """A week against the 30 days before: 60 sessions after 120 in 30 days (28
    a week) are more, and 25 are fewer than 28, not than 120."""
    week = 7 / 30
    assert growth.kind(60, 120, 100, 400, scale=week) == growth.GROWN
    assert growth.kind(60, 120, 400, 400, scale=week) == growth.STEADY
    assert growth.kind(25, 120, 130, 400, scale=week) == growth.FADING


def test_all_sessions_are_named_from_a_tenth():
    assert growth.all_words(growth.all_change(330, 200)) == "all sessions +65%"
    assert growth.all_words(growth.all_change(90, 100), "runs") == "all runs −10%"
    assert growth.all_words(growth.all_change(109, 100)) == ""
    assert growth.all_words(growth.all_change(5, 0)) == ""


@pytest.fixture
def busier(observe_project):
    """All sessions rose by 65%, from 200 to 330 a week: Refunds from 40 to
    100, Log in with the rest from 60 to 100, and Promo codes fell from 60 to
    50. As many of the first two end in a topic of Where AI falls short."""
    project = observe_project
    live(project)
    named = {
        name: topic(project, name) for name in ("Refunds", "Log in", "Promo codes")
    }
    short = {
        name: topic(project, name, lens="short") for name in ("Said done", "Too slow")
    }
    sessions(project, named["Refunds"], [20], short=short["Said done"])
    sessions(project, named["Log in"], [20], short=short["Too slow"])
    sessions(project, named["Promo codes"], [20])
    for owner, fault, before, now in (
        (named["Refunds"], short["Said done"], 40, 100),
        (named["Log in"], short["Too slow"], 60, 100),
        (named["Promo codes"], None, 60, 50),
        (None, None, 40, 80),
    ):
        sessions(project, owner, [9], each=before, short=fault)
        sessions(project, owner, [2], each=now, short=fault)
    return project, {**named, **short}


@pytest.mark.django_db
def test_every_page_says_the_same_topics_grew(busier):
    """The Topics list, Trends, the change cards and the topic's page."""
    project, topics = busier

    def volume(lens):
        return {
            name: [chip for chip in row["chips"] if chip in ("grew", "fewer")]
            for name, row in rows(project, lens).items()
        }

    assert volume("want") == {
        "Refunds": ["grew"],
        "Log in": [],
        "Promo codes": ["fewer"],
    }
    assert volume("short") == {"Said done": ["grew"], "Too slow": []}

    out, items = trends_of(project)
    assert {name: item["kind"] for name, item in items.items()} == {
        "Refunds": "grow",
        "Log in": "steady",
        "Promo codes": "fade",
    }
    # Each topic keeps its plain change; all sessions' own stands beside it.
    assert items["Refunds"]["pct_change"] == pytest.approx(1.5)
    assert out["answer"]["text"] == (
        "Refunds +150% · Promo codes fading · all sessions +65%"
    )

    (card,) = [c for c in cards_of(project, "short") if c["kind"] == "regression"]
    assert card["title"] == "Said done: 2.5×"
    assert card["tooltip"].endswith("the week before, all sessions +65%.")
    (card,) = [c for c in cards_of(project) if c["kind"] in ("grew", "fewer")]
    assert (card["title"], card["chip"]) == ("Refunds up 150% this week", "grew")

    for name, significant in (("Said done", True), ("Too slow", False)):
        page = topic_detail.detail(
            project,
            topics[name],
            window=WINDOW,
            compare="prev7",
            measure_id="ended_badly",
            unit_ids=None,
        )
        cell = next(cell for cell in page["metrics"] if cell["id"] == "sessions")
        assert cell["significant"] is significant
        assert cell["delta"] == pytest.approx(1.5 if significant else 2 / 3, abs=1e-3)
        assert cell["hint"] == "all sessions +65%"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "own, rest, change",
    [
        # Up 10% while all sessions doubled: a smaller part of them.
        ((40, 44), (60, 156), "all sessions +100%"),
        # Down half while all fell by 70%: a larger part.
        ((100, 50), (100, 10), "all sessions −70%"),
    ],
)
def test_no_page_calls_growth_what_the_topics_own_count_denies(
    observe_project, own, rest, change
):
    project = observe_project
    live(project)
    refunds = topic(project, "Refunds")
    sessions(project, refunds, [20])
    for owner, (before, now) in ((refunds, own), (None, rest)):
        sessions(project, owner, [9], each=before)
        sessions(project, owner, [2], each=now)

    assert not {"grew", "fewer"} & set(rows(project)["Refunds"]["chips"])
    out, items = trends_of(project)
    assert items["Refunds"]["kind"] == "steady"
    assert items["Refunds"]["pct_change"] == pytest.approx(own[1] / own[0] - 1)
    assert out["answer"]["text"] == f"No topic moved more than the rest · {change}"
    (cluster,) = clusters = [
        {
            "kind": "topic",
            "size": own[1],
            "prev_size": own[0],
            "flags": {"part_before": False},
        }
    ]
    map_read._flag_growth(clusters, own[1] + rest[1], own[0] + rest[0])
    assert cluster["flags"]["grew"] is False


@pytest.mark.django_db
def test_a_topic_page_is_set_against_the_filters_sessions(busier):
    """Its own units are not all sessions, whatever narrows its reads."""
    from tracer.models.topics import TopicSessionFact

    project, topics = busier
    facts = TopicSessionFact.objects.filter(project=project)
    kept = set(facts.values_list("unit_id", flat=True))
    page = topic_detail.detail(
        project,
        topics["Refunds"],
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=kept,
    )
    assert "grew" in page["topic"]["chips"]


def test_how_often_takes_its_tone_from_the_rule():
    """What moved on a topic of Where AI falls short: 350 to 440 sessions is
    red only where the topic grew."""

    def answer(volume, start=350, end=440, **extra):
        return moved.answer_for(
            "count",
            [],
            start,
            end,
            label="",
            unit="count",
            hib=False,
            volume=volume,
            **extra,
        )

    grown = answer(growth.GROWN)
    assert (grown["text"], grown["tone"]) == ("350 → 440 sessions (+26%)", "bad")
    held = answer(growth.STEADY, all_words="all sessions +65%")
    assert held["text"] == "350 → 440 sessions (+26%, all sessions +65%)"
    assert held["tone"] == "neutral"
    assert answer(growth.FADING, 440, 250)["tone"] == "good"
    assert answer(growth.STEADY, 440, 400)["tone"] == "neutral"


@pytest.mark.django_db
def test_trends_says_when_every_topic_rose_together(observe_project):
    live(observe_project)
    for name in ("Refunds", "Log in"):
        owner = topic(observe_project, name)
        sessions(observe_project, owner, [20])
        sessions(observe_project, owner, [9], each=40)
        sessions(observe_project, owner, [2], each=60)
    out, items = trends_of(observe_project)
    assert {item["kind"] for item in items.values()} == {"steady"}
    assert out["answer"]["text"] == (
        "No topic moved more than the rest · all sessions +50%"
    )
    assert WINDOW[1] - WINDOW[0] == timedelta(days=7)
