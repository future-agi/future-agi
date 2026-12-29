"""Worth your attention: the change cards (tracer/services/topics/changes.py).

Story kinds on the built-in lenses (a drop after a release, new, unmet,
silent, the cheaper route), the generated set on custom lenses (drop and
mixed, peaks, volume, unresolved), the hero, at most three cards with each
topic once, and the filtered notes (F123). Facts are written through
topics-2's store; the release attribution, the split suggestions and the
filters' reader are faked, but for the attribution's own reading of which
units carry a prompt release.
"""

from __future__ import annotations

import sys
import time
import types
import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracer.services.topics import (
    analytics,
    changes,
    freshness,
    release_attribution,
    scope,
    split,
    store,
)
from tracer.tests._topics import live, topic

pytestmark = pytest.mark.django_db

NOW = timezone.now().replace(microsecond=0)
WINDOW = (NOW - timedelta(days=7), NOW)
THIS_WEEK = NOW - timedelta(hours=2)
LAST_WEEK = NOW - timedelta(days=8)


@pytest.fixture(autouse=True)
def quiet_helpers(monkeypatch):
    """No release attribution, no split suggestions, no why lookup."""
    monkeypatch.setitem(sys.modules, "tracer.services.topics.release_attribution", None)
    monkeypatch.setitem(sys.modules, "tracer.services.why.lookup", None)
    monkeypatch.setattr(split, "suggest", lambda *args, **kwargs: [])


def attributed(monkeypatch, name="Prompt v2.4", at=None, version="", seen=None):
    """A release at ``at`` attributed to every topic, when the window asked
    about holds it; each window asked about is added to ``seen``."""
    module = types.ModuleType("tracer.services.topics.release_attribution")
    marker_id = str(uuid.uuid4())
    when = at or NOW - timedelta(days=3)

    def attribute(project, lens, topic_id, *, window, measure_id):
        if seen is not None:
            seen.append(window)
        if not window[0] <= when < window[1]:
            return []
        return [
            {
                "id": marker_id,
                "name": name,
                "at": when,
                "kind": "release",
                "version": version,
                "attributed": True,
                "rule": "rate_gap",
            }
        ]

    module.attribute = attribute
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return marker_id


def fact(project, owner, *, lens="want", started_at=THIS_WEEK, **fields):
    row = {
        "user_id": "",
        "started_at": started_at,
        "last_seen_at": started_at,
        "summary": "A session",
        "lens_readings": {},
        "outcome": "resolved",
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": {},
        "no_tool": False,
        "silent_failure": False,
        "language": "",
        "quotes": [],
        "broke_turn": None,
        "metrics": {},
        "attrs": {},
        "evals": {},
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started_at,
    }
    row.update(fields)
    made = store.upsert_fact(project, "sessions", str(uuid.uuid4()), **row)
    store.assign(
        project,
        lens,
        made,
        str(owner.id) if owner is not None else None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    return made


def weeks_ago(project, owner=None, lens="want"):
    """A session three weeks old (of ``owner``), so that a topic first seen this
    week is one the lens did not see before, and more than last week is growth."""
    return fact(project, owner, lens=lens, started_at=NOW - timedelta(days=21))


def many(
    project,
    owner,
    n,
    resolved,
    *,
    lens="want",
    started_at=THIS_WEEK,
    bad="unresolved",
    **fields,
):
    return [
        fact(
            project,
            owner,
            lens=lens,
            started_at=started_at,
            outcome="resolved" if i < resolved else bad,
            **fields,
        )
        for i in range(n)
    ]


def as_many_others(project, n=100):
    """``n`` sessions in no topic, this week and the week before: what a topic
    grew against."""
    for started_at in (THIS_WEEK, LAST_WEEK):
        many(project, None, n, n, started_at=started_at)


def also_in(project, facts, lens, owner):
    for made in facts:
        store.assign(
            project,
            lens,
            made,
            str(owner.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )


def cards(project, lens="want", **kwargs):
    kwargs.setdefault("window", WINDOW)
    kwargs.setdefault("compare", "prev7")
    kwargs.setdefault(
        "measure_id", "resolution_rate" if lens != "short" else "ended_badly"
    )
    kwargs.setdefault("unit_ids", None)
    kwargs.setdefault("filters", [])
    return changes.cards(project, lens, **kwargs)


def by_topic(result):
    return {card["topic_id"]: card for card in result["cards"]}


# ── Goals ───────────────────────────────────────────────────────────────────
def test_goal_rules():
    # A drop of 5 points or more: back to the level before, floored to 5.
    assert changes.rate_goal(0.61, 0.92, 0.8, True) == pytest.approx(0.9)
    # Below the average: up to it.
    assert changes.rate_goal(0.6, 0.62, 0.77, True) == pytest.approx(0.75)
    # Healthy: a step on from today.
    assert changes.rate_goal(0.91, 0.9, 0.8, True) == pytest.approx(0.95)
    assert changes.rate_goal(0.593, 0.36, 0.42, True) == pytest.approx(0.65)
    # Rounded down to today or under it: a step on too.
    assert changes.rate_goal(0.61, None, 0.63, True) == pytest.approx(0.65)
    # Between 5% and 95%, with nothing better to suggest from 95%.
    assert changes.rate_goal(1.0, None, None, True) is None
    assert changes.rate_goal(0.95, 1.0, None, True) is None
    # Lower is better mirrors the rule.
    assert changes.rate_goal(0.4, 0.1, 0.2, False) == pytest.approx(0.1)
    assert changes.rate_goal(0.2, 0.2, 0.4, False) == pytest.approx(0.15)
    assert changes.rate_goal(0.03, 0.03, 0.4, False) is None
    assert changes.count_goal(231, 150) == 150
    assert changes.count_goal(100, 98) == 70
    # A few a day still get a goal under today, down to one a day.
    assert changes.count_goal(4, 3.4) == 3
    assert changes.count_goal(3, 3) == 2
    assert changes.count_goal(1.2, None) is None


def test_a_suggested_goal_is_always_better_than_today():
    rates = [n / 200 for n in range(201)]
    for higher in (True, False):
        for value in rates:
            for other in (None, 0.0, 0.13, 0.42, 0.63, 0.97, 1.0):
                for average in (None, 0.0, 0.31, 0.63, 0.98):
                    goal = changes.rate_goal(value, other, average, higher)
                    if goal is None:
                        continue
                    today, aim = changes._whole_pct(value), changes._whole_pct(goal)
                    assert aim > today if higher else aim < today
    for per_day in [n / 7 for n in range(1, 900)]:
        for before in (None, per_day / 3, per_day / 1.2, per_day):
            goal = changes.count_goal(per_day, before)
            assert goal is None or 1 <= goal < per_day + 0.5


def test_a_step_on_from_today_makes_no_healthy_topic_a_bad_one():
    assert changes.behind(0.61, 0.92, 0.8, True)
    assert changes.behind(0.6, 0.62, 0.77, True)
    assert not changes.behind(0.91, 0.9, 0.8, True)
    assert not changes.behind(0.61, None, 0.63, True)
    assert changes.behind(0.4, 0.1, 0.2, False)
    assert not changes.behind(0.1, 0.1, 0.3, False)
    assert not changes.behind(None, 0.1, 0.3, False)


def test_a_concentration_counts_the_points_between_the_rates_it_shows():
    # QA: "Go is 20 points lower" sat beside 41% vs 62% (41.3 vs 61.7); the
    # reader subtracting the shown numbers gets 21.
    why = "Language = Go is 20 points lower on Write a DB migration"
    assert (
        changes._shown_points(why, 0.413, 0.617)
        == "Language = Go is 21 points lower on Write a DB migration"
    )
    # Halves round up, as the card prints them (0.125 is 13%).
    assert changes._shown_points(why, 0.125, 0.33).startswith(
        "Language = Go is 20 points"
    )
    # A reason with no points is kept as it is.
    assert changes._shown_points("Plan = Free", 0.1, 0.3) == "Plan = Free"


# ── Built-in lens stories ───────────────────────────────────────────────────
def test_a_drop_after_an_attributed_release_is_the_hero(observe_project, monkeypatch):
    live(observe_project)
    seen: list = []
    marker_id = attributed(monkeypatch, version="v2.4", seen=seen)
    refunds = topic(observe_project, "Refund status")
    login = topic(observe_project, "Login")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    many(observe_project, login, 100, 95)
    many(observe_project, login, 100, 95, started_at=LAST_WEEK)

    result = cards(observe_project)
    first = result["cards"][0]
    assert result["hero_id"] == "c1"
    assert first["id"] == "c1"
    assert first["kind"] == "regression"
    assert first["topic_id"] == str(refunds.id)
    assert first["title"] == "Refund status dropped after v2.4"
    # The card names the release as before: the version it names stays out.
    assert first["marker"] == {
        "id": marker_id,
        "name": "Prompt v2.4",
        "at": NOW - timedelta(days=3),
    }
    # The release is looked for over the 14 days the card's chart draws.
    assert seen
    assert all(window == (NOW - timedelta(days=14), NOW) for window in seen)
    assert first["chip"] == "got_worse"
    assert first["goal"] == pytest.approx(0.9)
    assert first["value"]["now"] == pytest.approx(0.61)
    assert first["value"]["before"] == pytest.approx(0.92)
    assert first["action"] == {"id": "simulate_fix", "label": "Simulate fix"}
    assert len(first["series"]) == 14
    # A drop's points are the measure a day, and carry it as the measure too.
    assert all(point["measure"] == point["value"] for point in first["series"])
    assert first["filtered_note"] is None
    assert first["tooltip"].startswith("Resolution rate 92% to 61% this week.")
    # Its fix can be simulated, and the tooltip says so.
    assert first["tooltip"].endswith(", where a fix can be tested.")


def test_cards_beside_a_row_take_the_week_befores_count_from_it(
    observe_project, monkeypatch
):
    """All projects reads the units of the week before for its row. Its card,
    which sets a topic's growth against them, does not count them again."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    login = topic(observe_project, "Login")
    for owner, now, before in ((refunds, 90, 40), (login, 100, 100)):
        many(observe_project, owner, now, now // 2)
        many(observe_project, owner, before, before, started_at=LAST_WEEK)
    counted = cards(observe_project)
    assert counted["cards"]

    cache.clear()
    monkeypatch.setattr(changes.analytics, "_prior_counts", None)
    assert cards(observe_project, _before_of=lambda: 140) == counted


def test_a_short_window_still_names_the_release_its_chart_shows(
    observe_project, monkeypatch
):
    # The past 24 hours hold no release, but the card's 14 days do.
    live(observe_project)
    seen: list = []
    marker_id = attributed(monkeypatch, at=NOW - timedelta(days=3), seen=seen)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 100, 61)
    # The same day a week before, which a day's window is set against.
    many(
        observe_project,
        refunds,
        100,
        92,
        started_at=NOW - timedelta(days=7, hours=12),
    )
    day = (NOW - timedelta(days=1), NOW)
    first = cards(observe_project, window=day)["cards"][0]
    assert first["kind"] == "regression"
    assert first["title"] == "Refund status dropped after v2.4"
    assert first["marker"]["id"] == marker_id
    assert seen
    assert all(window == (NOW - timedelta(days=14), NOW) for window in seen)


def test_a_drop_without_a_release_keeps_the_plain_title(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    first = cards(observe_project)["cards"][0]
    assert first["title"] == "Refund status dropped"
    assert first["marker"] is None


def test_a_release_title_drops_only_a_prefix_before_a_version():
    assert changes._short_marker("Prompt v2.4") == "v2.4"
    assert changes._short_marker("Voice model v3") == "v3"
    # "after 1.9" would name nothing: the release keeps its whole name.
    assert changes._short_marker("Agent 1.9") == "Agent 1.9"
    assert changes._short_marker("Prompt vivid") == "Prompt vivid"
    assert changes._short_marker("Checkout 2") == "Checkout 2"


def test_a_drop_after_a_release_without_a_version_names_it_whole(
    observe_project, monkeypatch
):
    live(observe_project)
    attributed(monkeypatch, name="Agent 1.9")
    upgrade = topic(observe_project, "Upgrade a dependency")
    many(observe_project, upgrade, 100, 61)
    many(observe_project, upgrade, 100, 92, started_at=LAST_WEEK)
    first = cards(observe_project)["cards"][0]
    assert first["title"] == "Upgrade a dependency dropped after Agent 1.9"


def test_a_worse_rise_is_called_a_rise(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    first = cards(observe_project, measure_id="unresolved_rate")["cards"][0]
    assert first["kind"] == "regression"
    assert first["title"] == "Refund status: unresolved rate up"
    tooltip = first["tooltip"]
    assert tooltip.startswith("Unresolved rate 8% to 39% this week.")
    assert "Biggest rise this week: picked by the rise in unresolved rate" in tooltip
    assert "drop" not in tooltip


def test_a_rise_of_a_cost_is_no_alarm(observe_project):
    # Half as much again: a card that says it is not tested, never "Got
    # worse", and not the topic to fix first.
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 40, 40, metrics={"cost_usd": 0.15})
    many(
        observe_project,
        refunds,
        40,
        40,
        started_at=LAST_WEEK,
        metrics={"cost_usd": 0.1},
    )
    result = cards(observe_project, measure_id="cost_per_session")
    card = by_topic(result)[str(refunds.id)]
    assert card["title"] == "Refund status: cost per session up"
    assert card["value"]["delta"] == pytest.approx(0.05)
    assert card["chip"] == "worth_a_look"
    assert card["tooltip"].startswith(
        "Cost per session $0.10 to $0.15 this week, not tested against chance."
    )
    assert card["action"]["id"] == "open_topic"
    assert result["hero_id"] is None


@pytest.mark.parametrize("handoff", [False, True])
def test_an_expected_handoff_is_never_concentrated_or_the_hero(
    observe_project, monkeypatch, handoff
):
    live(observe_project)
    nurse = topic(observe_project, "Speak to a nurse", expected_handoff=handoff)
    booking = topic(observe_project, "Book an appointment")
    many(observe_project, nurse, 100, 20)
    many(observe_project, nurse, 100, 20, started_at=LAST_WEEK)
    many(observe_project, booking, 100, 95)
    many(observe_project, booking, 100, 95, started_at=LAST_WEEK)
    monkeypatch.setattr(
        split,
        "suggest",
        lambda *args, **kwargs: [
            {
                "gap": -0.11,
                "why": "language = English is 11 points lower than the rest",
                "label": "English",
            }
        ],
    )

    result = cards(observe_project)
    card = by_topic(result)[str(nurse.id)]
    if handoff:
        # Its low rate is by design: no "worst on" card, and never the hero.
        assert card["kind"] != "concentration"
        assert result["hero_id"] is None
        assert card["action"]["id"] == "open_topic"
    else:
        assert card["kind"] == "concentration"
        assert card["title"] == "Speak to a nurse: worst on English"
        assert result["hero_id"] == card["id"]


@pytest.mark.parametrize(
    ("label", "group", "words"),
    [
        ("Language", "Language = English", "worst on English"),
        ("Turn number", "Turn number ≥ 4", "worst where Turn number is 4 or more"),
        ("Turn number", "Turn number < 2", "worst where Turn number is under 2"),
        ("Turn number", "Turn number 2–4", "worst where Turn number is 2–4"),
        ("English", "", "worst on English"),
    ],
)
def test_a_concentrated_card_names_its_group_in_words(label, group, words):
    why = f"{group} is 20 points lower on Math" if group else ""
    assert changes._worst_group({"label": label, "why": why}) == words


def test_a_concentrated_card_draws_the_group_against_the_rest(
    observe_project, monkeypatch
):
    # It showed only the topic's own rate and its week's change; the group
    # against the rest of its topic is what it is about.
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    refill = topic(observe_project, "Prescription refill")
    booking = topic(observe_project, "Book an appointment")
    many(observe_project, refunds, 100, 61)
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK)
    many(observe_project, refill, 100, 20)
    many(observe_project, refill, 100, 20, started_at=LAST_WEEK)
    many(observe_project, booking, 100, 95)
    many(observe_project, booking, 100, 95, started_at=LAST_WEEK)
    monkeypatch.setattr(
        split,
        "suggest",
        lambda *args, **kwargs: [
            {
                "gap": -0.2,
                "why": "Version = Concierge 3.1 is 20 points lower on Prescription refill",
                "label": "Version",
                "group_value": 0.1,
                "rest_value": 0.3,
            }
        ],
    )

    result = cards(observe_project)
    card = by_topic(result)[str(refill.id)]
    assert card["kind"] == "concentration"
    assert result["hero_id"] != card["id"]
    assert card["value"] == {
        "now": pytest.approx(0.1),
        "before": pytest.approx(0.3),
        "unit": "pct",
        "delta": pytest.approx(-0.2),
    }


def _score_concentration(monkeypatch, item: dict) -> dict:
    """The one "worst on" candidate of a bad topic on a score measure."""
    monkeypatch.setattr(split, "suggest", lambda *args, **kwargs: [item])
    tid = str(uuid.uuid4())
    by_id = {tid: {"name": "Refunds", "sessions": 100, "measure": {"value": 1400.0}}}
    candidates: dict = {}
    changes._concentration_cards(
        candidates,
        by_id,
        lambda _tid: {"bad": True},
        set(),
        object(),
        "want",
        WINDOW,
        "attr:tokens",
        None,
        "score",
    )
    (card,) = candidates["concentration"]
    return card


def test_a_concentrated_card_on_a_score_keeps_its_unit(monkeypatch):
    # A numeric attribute is a score: no "points" rewrite, never a percentage.
    why = "Model = a is 25% higher on Refunds"
    card = _score_concentration(
        monkeypatch,
        {"gap": -0.25, "why": why, "group_value": 1500.0, "rest_value": 1200.0},
    )
    assert card["tooltip"] == why
    assert card["value"]["unit"] == "score"
    assert (card["value"]["now"], card["value"]["before"]) == (1500.0, 1200.0)

    # Without the group's own values it shows the topic's score, still a score.
    card = _score_concentration(monkeypatch, {"gap": -0.25, "why": why})
    assert card["value"]["unit"] == "score"
    assert (card["value"]["now"], card["value"]["before"]) == (1400.0, None)


def test_the_cards_pass_the_catalogs_unit_to_worst_on(observe_project, monkeypatch):
    # The cards read the measure's unit from the project's catalog once and
    # hand that same unit to the "worst on" cards.
    from tracer.services.topics import measures

    live(observe_project)
    refill = topic(observe_project, "Prescription refill")
    many(observe_project, refill, 60, 50, attrs={"tokens": 1000.0})
    before = {"started_at": LAST_WEEK, "attrs": {"tokens": 1500.0}}
    many(observe_project, refill, 60, 50, **before)
    seen: list[str] = []
    monkeypatch.setattr(
        changes,
        "_concentration_cards",
        lambda candidates, *args: seen.append(args[-1]),
    )

    cards(observe_project, measure_id="attr:tokens")
    assert seen == [measures.describe(observe_project, "attr:tokens", "want")["unit"]]
    assert seen == ["score"]


def test_the_catch_all_other_is_never_concentrated_or_the_hero(
    observe_project, monkeypatch
):
    live(observe_project)
    other = topic(observe_project, "Other")
    booking = topic(observe_project, "Book an appointment")
    many(observe_project, other, 100, 20)
    many(observe_project, other, 100, 20, started_at=LAST_WEEK)
    many(observe_project, booking, 100, 95)
    many(observe_project, booking, 100, 95, started_at=LAST_WEEK)
    monkeypatch.setattr(
        split,
        "suggest",
        lambda *args, **kwargs: [
            {"gap": -0.21, "why": "clinic = Downtown is 21 points lower"}
        ],
    )

    result = cards(observe_project)
    card = by_topic(result).get(str(other.id))
    # Nobody can fix Other as a topic: no "worst on" card, never the hero.
    assert card is None or card["kind"] != "concentration"
    assert result["hero_id"] is None or (
        card is None or result["hero_id"] != card["id"]
    )


def test_a_new_topic_card(observe_project):
    live(observe_project)
    weeks_ago(observe_project)
    fresh = topic(observe_project, "Gift cards", first_seen_at=NOW - timedelta(days=2))
    many(observe_project, fresh, 40, 30)
    card = by_topic(cards(observe_project))[str(fresh.id)]
    assert card["kind"] == "new"
    assert card["title"] == "New: Gift cards"
    assert card["tooltip"].endswith("25% end unresolved.")
    assert card["chip"] == "new"
    assert card["action"]["id"] == "open_topic"
    # A card that counts draws units a day, and still carries the measure a
    # day, so the measure can be drawn for it too.
    assert all("measure" in point for point in card["series"])
    busy = [point for point in card["series"] if point["sessions"]]
    assert [point["value"] for point in busy] == [40]
    assert busy[0]["measure"] == pytest.approx(0.75)


def test_an_unmet_card(observe_project):
    live(observe_project)
    address = topic(observe_project, "Address change")
    many(observe_project, address, 40, 10, no_tool=True)
    result = cards(observe_project)
    card = by_topic(result)[str(address.id)]
    assert card["kind"] == "unmet"
    assert card["title"] == "Unmet: Address change"
    assert card["chip"] == "no_tool"
    assert card["action"]["id"] == "copy_request"
    assert result["hero_id"] is None


def test_the_silent_card_thresholds(observe_project):
    live(observe_project)
    quiet = topic(observe_project, "Order status")
    small = topic(observe_project, "Rare thing")
    noisy = topic(observe_project, "Login")
    rest = topic(observe_project, "Billing")
    many(
        observe_project,
        quiet,
        40,
        40,
        signals={"reasked": 1},
        metrics={"error_count": 0},
    )
    many(
        observe_project,
        small,
        20,
        20,
        signals={"reasked": 1},
        metrics={"error_count": 0},
    )
    many(
        observe_project,
        noisy,
        40,
        40,
        signals={"reasked": 1},
        metrics={"error_count": 2},
    )
    many(
        observe_project,
        rest,
        300,
        300,
        signals={"reasked": 0},
        metrics={"error_count": 0},
    )
    result = by_topic(cards(observe_project))
    card = result[str(quiet.id)]
    assert card["kind"] == "silent"
    assert card["title"] == "Order status: users struggle, few errors logged"
    assert card["chip"] == "no_errors"
    assert "of users asked again" in card["tooltip"]
    assert card["tooltip"].endswith("Error Feed shows little.")
    # Too few units, or errors logged: no silent card.
    assert str(small.id) not in result or result[str(small.id)]["kind"] != "silent"
    assert str(noisy.id) not in result or result[str(noisy.id)]["kind"] != "silent"


def test_no_silent_card_for_asking_for_a_person_on_a_hand_off_topic(observe_project):
    live(observe_project)
    human = topic(observe_project, "Talk to a human", expected_handoff=True)
    desk = topic(observe_project, "Help desk")
    rest = topic(observe_project, "Billing")
    for owner in (human, desk):
        many(
            observe_project,
            owner,
            40,
            40,
            signals={"asked_human": 1},
            metrics={"error_count": 0},
        )
    many(
        observe_project,
        rest,
        300,
        300,
        signals={"asked_human": 0},
        metrics={"error_count": 0},
    )
    silent = {
        card["topic_id"]
        for card in cards(observe_project)["cards"]
        if card["kind"] == "silent"
    }
    # The same counts on a topic where a hand-off is not expected: a card.
    assert str(desk.id) in silent
    assert str(human.id) not in silent


def two_models(project, owner):
    """200 sessions this week, all resolved: half on a model that costs $0.10
    a session, half on one that costs $0.04, 43% under the two together."""
    for model, cost in (("big", 0.1), ("small", 0.04)):
        many(
            project,
            owner,
            100,
            100,
            metrics={"cost_usd": cost},
            attrs={"model": model},
        )


def test_the_cost_card_with_a_cheaper_model(observe_project):
    live(observe_project)
    status = topic(observe_project, "Order status")
    two_models(observe_project, status)
    card = by_topic(cards(observe_project))[str(status.id)]
    assert card["kind"] == "cost"
    assert card["title"] == (
        "Same answers for less: Order status on a cheaper route (estimated 43% lower cost)"
    )
    assert card["chip"] == "costs_most"
    assert card["value"]["now"] == pytest.approx(0.07)
    assert card["value"]["before"] == pytest.approx(0.04)
    assert card["value"]["unit"] == "usd"


@pytest.mark.parametrize("small", [None, 0.0999, 0.08])
def test_no_cost_card_without_a_real_saving(observe_project, small):
    # No other model, one that costs the same ("estimated 0% lower cost"),
    # and one 11% under the topic's own: less than its page asks of a route.
    live(observe_project)
    status = topic(observe_project, "Order status")
    for model, cost in (("big", 0.1), ("small", small)):
        if cost is None:
            continue
        many(
            observe_project,
            status,
            50,
            50,
            metrics={"cost_usd": cost},
            attrs={"model": model},
        )
    assert "cost" not in [card["kind"] for card in cards(observe_project)["cards"]]


def test_the_cost_card_says_costs_the_most_only_on_the_biggest_spend(
    observe_project,
):
    # QA (coding): the list marked Refactor a module "Costs the most" while
    # the cheaper-route card gave the same chip to Explain this code.
    live(observe_project)
    status = topic(observe_project, "Order status")
    two_models(observe_project, status)
    refactor = topic(observe_project, "Refactor a module")
    many(observe_project, refactor, 100, 30, metrics={"cost_usd": 0.5})
    result = cards(observe_project)
    card = by_topic(result)[str(status.id)]
    assert card["kind"] == "cost"
    # Not the list's biggest spend.
    assert "costs_most" not in [card["chip"] for card in result["cards"]]


def test_the_cost_card_says_could_run_cheaper_where_a_cheaper_model_serves_it(
    observe_project,
):
    live(observe_project)
    status = topic(observe_project, "Order status")
    for model, cost in (("big", 0.1), ("small", 0.04)):
        many(
            observe_project,
            status,
            50,
            50,
            metrics={"cost_usd": cost},
            attrs={"model": model},
        )
    refactor = topic(observe_project, "Refactor a module")
    many(observe_project, refactor, 100, 30, metrics={"cost_usd": 0.5})
    card = by_topic(cards(observe_project))[str(status.id)]
    assert card["kind"] == "cost"
    assert card["chip"] == "cheaper"


def test_the_cost_card_follows_the_lists_spend_share_rule(observe_project):
    # The list marks the top spend "Costs the most" only when it holds 20%
    # of the spend: here Order status is the biggest at 18%, so the list
    # marks none and the card does not say it either.
    live(observe_project)
    status = topic(observe_project, "Order status")
    for model, cost in (("big", 0.14), ("small", 0.06)):
        many(
            observe_project,
            status,
            50,
            50,
            metrics={"cost_usd": cost},
            attrs={"model": model},
        )
    for name in ("Billing", "Returns", "Shipping", "Coupons", "Accounts"):
        other = topic(observe_project, name)
        many(observe_project, other, 100, 100, metrics={"cost_usd": 0.09})
    rows = analytics.topic_rows(
        observe_project,
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
    )
    assert not [row for row in rows if "costs_most" in row["chips"]]
    card = by_topic(cards(observe_project))[str(status.id)]
    assert card["kind"] == "cost"
    assert card["chip"] == "cheaper"


def test_the_cheaper_route_comes_before_worst_on_cards(observe_project, monkeypatch):
    # The design's coding overview: a drop, a new topic, then the cost card
    # (data.js whatChanged). Two "worst on" topics filled the last slots
    # before, so the cheaper route never showed.
    live(observe_project)
    fresh = topic(observe_project, "Fix CI", first_seen_at=NOW - timedelta(days=2))
    many(observe_project, fresh, 40, 30)
    for name, resolved in (("Speak to a nurse", 20), ("Billing question", 30)):
        worse = topic(observe_project, name)
        many(observe_project, worse, 100, resolved)
        many(observe_project, worse, 100, resolved, started_at=LAST_WEEK)
    status = topic(observe_project, "Order status")
    weeks_ago(observe_project, status)
    two_models(observe_project, status)
    monkeypatch.setattr(
        split,
        "suggest",
        lambda *args, **kwargs: [
            {
                "gap": -0.11,
                "why": "language = English is 11 points lower than the rest",
                "label": "English",
            }
        ],
    )

    result = cards(observe_project)

    assert [card["kind"] for card in result["cards"]] == [
        "new",
        "cost",
        "concentration",
    ]
    assert by_topic(result)[str(status.id)]["chip"] == "costs_most"


def test_the_coding_overview_reads_a_drop_a_new_topic_and_the_cost_card(
    observe_project, monkeypatch
):
    # The design's coding set (data.js codingContent): a drop, a new topic,
    # then the cost card, with two "worst on" topics left out. The live
    # coding project has that shape: Upgrade a dependency dropped, Fix CI is
    # new, and Explain this code is the well-served, high-volume spend.
    live(observe_project)
    upgrade = topic(observe_project, "Upgrade a dependency")
    many(observe_project, upgrade, 100, 40)
    many(observe_project, upgrade, 100, 90, started_at=LAST_WEEK)
    fresh = topic(observe_project, "Fix CI", first_seen_at=NOW - timedelta(days=2))
    many(observe_project, fresh, 40, 30)
    for name, resolved in (("Write a DB migration", 20), ("Add an endpoint", 30)):
        worse = topic(observe_project, name)
        many(observe_project, worse, 100, resolved)
        many(observe_project, worse, 100, resolved, started_at=LAST_WEEK)
    explain = topic(observe_project, "Explain this code")
    weeks_ago(observe_project, explain)
    two_models(observe_project, explain)
    monkeypatch.setattr(
        split,
        "suggest",
        lambda *args, **kwargs: [
            {
                "gap": -0.11,
                "why": "repo = Go is 11 points lower than the rest",
                "label": "Go",
            }
        ],
    )

    result = cards(observe_project)

    assert [card["kind"] for card in result["cards"]] == [
        "regression",
        "new",
        "cost",
    ]
    assert [card["topic_id"] for card in result["cards"]] == [
        str(upgrade.id),
        str(fresh.id),
        str(explain.id),
    ]


def test_a_count_story_leads_though_its_rate_fell(observe_project):
    # Two and a half times as many a day, though fewer of them end badly:
    # on falls short the count is the story, so it still leads with
    # Simulate fix (only a count that fell would not).
    live(observe_project)
    broke = topic(observe_project, "Said done, tool failed", lens="short")
    many(observe_project, broke, 100, 50, lens="short")
    many(observe_project, broke, 40, 4, lens="short", started_at=LAST_WEEK)
    as_many_others(observe_project)
    weeks_ago(observe_project, broke, lens="short")
    result = cards(observe_project, lens="short")
    first = result["cards"][0]
    assert first["kind"] == "regression"
    assert first["value"]["unit"] == "count"
    assert result["hero_id"] == first["id"]
    assert first["action"]["id"] == "simulate_fix"


def test_a_count_drop_on_falls_short(observe_project):
    live(observe_project)
    broke = topic(observe_project, "Said done, tool failed", lens="short")
    many(observe_project, broke, 100, 0, lens="short")
    many(observe_project, broke, 40, 0, lens="short", started_at=LAST_WEEK)
    as_many_others(observe_project)
    weeks_ago(observe_project, broke, lens="short")
    first = cards(observe_project, lens="short")["cards"][0]
    assert first["kind"] == "regression"
    assert first["title"] == "Said done, tool failed: 2.5×"
    assert first["value"]["unit"] == "count"
    assert first["goal"] is not None


def test_a_count_a_day_is_set_against_a_day_of_the_30_before(observe_project):
    # 140 this week and 150 in the 30 days before: 20 a day against 5 a day,
    # not "5 a week".
    live(observe_project)
    broke = topic(observe_project, "Said done, tool failed", lens="short")
    for owner, now in ((broke, 140), (None, 40)):
        many(observe_project, owner, now, 0, lens="short")
        started_at = NOW - timedelta(days=20)
        many(observe_project, owner, 150, 0, lens="short", started_at=started_at)
    # The 30 days are held from their first.
    first_day = NOW - timedelta(days=36, hours=12)
    fact(observe_project, None, lens="short", started_at=first_day)
    found = cards(observe_project, lens="short", compare="prev30")
    card = by_topic(found)[str(broke.id)]
    assert card["kind"] == "regression"
    assert card["title"] == "Said done, tool failed: 4×"
    assert card["tooltip"].startswith(
        "20 sessions a day this week, against 5 a day in the 30 days before"
    )


# ── The generated set (custom and feel lenses) ──────────────────────────────
def test_the_custom_lens_generator(observe_project):
    live(
        observe_project,
        lenses=["want", {"id": "reason", "name": "Reason", "question": "Why?"}],
    )
    drop = topic(observe_project, "Late refund", lens="reason")
    peak = topic(observe_project, "Card declined", lens="reason")
    grew = topic(observe_project, "Bigger", lens="reason")
    weeks_ago(observe_project)
    weeks_ago(observe_project, grew, lens="reason")
    gift = topic(observe_project, "Gift cards", first_seen_at=NOW - timedelta(days=1))
    billing = topic(observe_project, "Billing")

    dropped = many(observe_project, drop, 100, 60, lens="reason")
    many(observe_project, drop, 100, 90, lens="reason", started_at=LAST_WEEK)
    also_in(observe_project, dropped[:20], "want", gift)
    peaked = many(observe_project, peak, 40, 40, lens="reason")
    also_in(observe_project, peaked, "want", billing)
    many(observe_project, grew, 60, 60, lens="reason")
    many(observe_project, grew, 40, 40, lens="reason", started_at=LAST_WEEK)
    # As many sessions in all as this week: Bigger grew against them.
    many(observe_project, None, 60, 60, lens="reason", started_at=LAST_WEEK)

    result = cards(observe_project, lens="reason")
    kinds = [card["kind"] for card in result["cards"]]
    assert kinds == ["mix_changed", "peaks", "grew"]
    mixed, peaks, volume = result["cards"]
    assert mixed["title"] == "Late refund: the mix changed"
    assert mixed["tooltip"].startswith("New Gift cards (")
    assert mixed["tooltip"].endswith("is 20% of it now.")
    assert peaks["title"] == "Card declined peaks on billing"
    assert peaks["value"]["now"] == pytest.approx(1.0)
    assert volume["title"] == "Bigger up 50% this week"
    assert volume["chip"] == "grew"
    assert len({card["topic_id"] for card in result["cards"]}) == 3
    assert result["hero_id"] is None


def test_the_generator_fills_with_unresolved_topics(observe_project):
    live(
        observe_project,
        lenses=["want", {"id": "reason", "name": "Reason", "question": "Why?"}],
    )
    worst = topic(observe_project, "Lost parcel", lens="reason")
    many(observe_project, worst, 30, 15, lens="reason")
    card = cards(observe_project, lens="reason")["cards"][0]
    assert card["kind"] == "most_unresolved"
    assert card["title"] == "Lost parcel: 50% end unresolved"
    assert card["chip"] == "worth_a_look"
    assert card["tooltip"] == "15 of its 30 sessions this week ended unresolved."


@pytest.mark.parametrize("lens", ["want", "reason"])
def test_a_handful_of_sessions_makes_no_unresolved_card(observe_project, lens):
    # One conversation of five is 20% unresolved: no card, on a built-in
    # grouping or a custom one. A topic with 30 sessions still gets its own.
    live(
        observe_project,
        lenses=["want", {"id": "reason", "name": "Reason", "question": "Why?"}],
    )
    small = topic(observe_project, "Coding help", lens=lens)
    many(observe_project, small, 5, 4, lens=lens)
    assert cards(observe_project, lens=lens)["cards"] == []

    cache.clear()
    big = topic(observe_project, "Lost parcel", lens=lens)
    many(observe_project, big, 30, 24, lens=lens)
    shown = cards(observe_project, lens=lens)["cards"]
    assert [card["title"] for card in shown] == ["Lost parcel: 20% end unresolved"]


def test_at_most_three_cards_each_topic_once(observe_project):
    live(observe_project)
    for i in range(5):
        owner = topic(
            observe_project, f"Topic {i}", first_seen_at=NOW - timedelta(days=1)
        )
        many(observe_project, owner, 40, 10, no_tool=True)
    result = cards(observe_project)
    assert len(result["cards"]) == 3
    assert len({card["topic_id"] for card in result["cards"]}) == 3
    assert [card["id"] for card in result["cards"]] == ["c1", "c2", "c3"]


def test_a_topic_that_clearly_got_better_is_never_the_hero(observe_project):
    # Still below the project's level, but up 30 points on the week before:
    # it is not the one to fix first, and offers no Simulate fix.
    live(observe_project)
    billing = topic(observe_project, "Billing question")
    login = topic(observe_project, "Login")
    many(observe_project, billing, 100, 40)
    many(observe_project, billing, 100, 10, started_at=LAST_WEEK)
    many(observe_project, login, 100, 95)
    many(observe_project, login, 100, 95, started_at=LAST_WEEK)

    result = cards(observe_project)
    card = by_topic(result).get(str(billing.id))
    assert card is not None
    assert result["hero_id"] is None
    assert card["action"]["id"] == "open_topic"


def test_feel_cards_are_never_the_hero(observe_project):
    live(observe_project)
    calm = topic(observe_project, "Calm", lens="feel")
    many(observe_project, calm, 100, 61, lens="feel")
    many(observe_project, calm, 100, 92, lens="feel", started_at=LAST_WEEK)
    result = cards(observe_project, lens="feel")
    assert result["cards"][0]["kind"] == "regression"
    assert result["hero_id"] is None
    assert result["cards"][0]["action"]["id"] == "open_topic"
    # It only opens its topic, so it never says a fix can be tested there.
    tooltip = result["cards"][0]["tooltip"]
    assert "where a fix can be tested" not in tooltip
    assert tooltip.endswith("times sessions.")


# ── Filtered notes (F123) ───────────────────────────────────────────────────
def fake_scope(monkeypatch, by_window):
    """The filters keep ``by_window(window)`` units."""
    monkeypatch.setattr(
        scope,
        "matching_unit_ids",
        lambda project_id, unit, filters, window, limit=50000: by_window(window),
    )


FILTER = [
    {
        "column_id": "service_version",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "v2.4",
        },
    }
]


def test_filtered_to_the_release_only_there_is_no_before(observe_project, monkeypatch):
    live(observe_project)
    attributed(monkeypatch, name="v2.4")
    refunds = topic(observe_project, "Refund status")
    now_facts = many(
        observe_project, refunds, 100, 61, attrs={"service_version": "v2.4"}
    )
    many(
        observe_project,
        refunds,
        100,
        92,
        started_at=LAST_WEEK,
        attrs={"service_version": "v2.3"},
    )
    kept = {f.unit_id for f in now_facts}
    # Before the release no unit carries v2.4: the filters keep none there.
    fake_scope(monkeypatch, lambda window: kept if window[1] > WINDOW[0] else set())
    first = cards(observe_project, unit_ids=kept, filters=FILTER)["cards"][0]
    assert first["filtered_note"] == "Filtered to v2.4 only, so there is no before"
    assert first["marker"] is None
    assert first["value"]["before"] is None
    # With no before there is no drop to name: the card names the topic.
    assert first["title"] == "Refund status"


# A topic new this week keeps no unit in the week before, so under any filter
# one such topic had every unit of that week read for every topic (6 s on ten
# times the demo week), for a before it has none of.
def test_only_the_topics_left_no_before_are_read_unfiltered(
    observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    delivery = topic(observe_project, "Delivery")
    fresh = topic(observe_project, "New request")
    now_facts, before_facts = [], []
    for owner, resolved, was, kept_before in (
        (refunds, 24, 38, 40),
        (delivery, 20, 39, 10),
        (fresh, 30, None, 0),
    ):
        now_facts += many(observe_project, owner, 40, resolved)
        if was is not None:
            before_facts += many(observe_project, owner, 40, was, started_at=LAST_WEEK)[
                :kept_before
            ]
    kept = {f.unit_id for f in now_facts}
    kept_before = {f.unit_id for f in before_facts}
    fake_scope(
        monkeypatch, lambda window: kept if window[1] > WINDOW[0] else kept_before
    )
    asked = []
    read = analytics.topic_aggregates

    def aggregates(*args, **kwargs):
        if kwargs["unit_ids"] is None:
            asked.append(kwargs["topic_ids"])
        return read(*args, **kwargs)

    monkeypatch.setattr(analytics, "topic_aggregates", aggregates)
    status_filter = [scope_item("status", "equals", "ERROR")]
    found = by_topic(cards(observe_project, unit_ids=kept, filters=status_filter))
    # Read without the filters only for the two topics with too few units
    # before: one's drop is found against every unit of its week before.
    assert [sorted(ids) for ids in asked] == [sorted([str(delivery.id), str(fresh.id)])]
    assert found[str(refunds.id)]["value"]["before"] == pytest.approx(0.95)
    assert str(delivery.id) in found


def scope_item(column_id, op, value):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def test_filters_that_leave_the_release_out(observe_project, monkeypatch):
    live(observe_project)
    attributed(monkeypatch, name="v2.4")
    refunds = topic(observe_project, "Refund status")
    now_facts = many(
        observe_project, refunds, 100, 61, attrs={"service_version": "v2.3"}
    )
    before = many(
        observe_project,
        refunds,
        100,
        92,
        started_at=LAST_WEEK,
        attrs={"service_version": "v2.3"},
    )
    kept = {f.unit_id for f in now_facts}
    kept_before = {f.unit_id for f in before}
    fake_scope(
        monkeypatch, lambda window: kept if window[1] > WINDOW[0] else kept_before
    )
    first = cards(observe_project, unit_ids=kept, filters=FILTER)["cards"][0]
    assert (
        first["filtered_note"]
        == "The filters leave out v2.4, so this drop is not in these sessions"
    )
    assert first["marker"] is None
    assert first["value"]["before"] == pytest.approx(0.92)


def test_filters_that_leave_the_release_out_name_a_worse_rise(
    observe_project, monkeypatch
):
    # Lower is better on the unresolved rate: the worse change is a rise.
    live(observe_project)
    attributed(monkeypatch, name="v2.4")
    refunds = topic(observe_project, "Refund status")
    now_facts = many(
        observe_project, refunds, 100, 61, attrs={"service_version": "v2.3"}
    )
    before = many(
        observe_project,
        refunds,
        100,
        92,
        started_at=LAST_WEEK,
        attrs={"service_version": "v2.3"},
    )
    kept = {f.unit_id for f in now_facts}
    kept_before = {f.unit_id for f in before}
    fake_scope(
        monkeypatch, lambda window: kept if window[1] > WINDOW[0] else kept_before
    )
    result = cards(
        observe_project, unit_ids=kept, filters=FILTER, measure_id="unresolved_rate"
    )
    first = result["cards"][0]
    assert first["kind"] == "regression"
    assert (
        first["filtered_note"]
        == "The filters leave out v2.4, so this rise is not in these sessions"
    )
    assert "drop" not in first["filtered_note"]
    assert first["marker"] is None


PROMPT_FILTER = [
    {
        "column_id": "prompt_version",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "v2.4",
        },
    }
]


def test_filtered_to_a_prompt_release_by_the_version_it_names(
    observe_project, monkeypatch
):
    # "Prompt v2.4" is on the units as their prompt version "v2.4" only.
    live(observe_project)
    attributed(monkeypatch, name="Prompt v2.4", version="v2.4")
    refunds = topic(observe_project, "Refund status")
    now_facts = many(
        observe_project, refunds, 100, 61, attrs={"prompt_version": "v2.4"}
    )
    many(
        observe_project,
        refunds,
        100,
        92,
        started_at=LAST_WEEK,
        attrs={"prompt_version": "v2.3"},
    )
    kept = {f.unit_id for f in now_facts}
    fake_scope(monkeypatch, lambda window: kept if window[1] > WINDOW[0] else set())
    first = cards(observe_project, unit_ids=kept, filters=PROMPT_FILTER)["cards"][0]
    assert (
        first["filtered_note"] == "Filtered to Prompt v2.4 only, so there is no before"
    )
    assert first["marker"] is None
    assert first["value"]["before"] is None
    # With no before there is no drop to name: the card names the topic.
    assert first["title"] == "Refund status"


# A release late in the week before leaves the filter units there too, all
# after the release (123 on the demo): they were read as the before, the
# drop vanished and the card with it.
def test_a_filter_on_the_release_reads_no_before_from_units_after_it(
    observe_project, monkeypatch
):
    live(observe_project)
    attributed(monkeypatch, name="Prompt v2.4", version="v2.4")
    refunds = topic(observe_project, "Refund status")
    now_facts = many(
        observe_project, refunds, 100, 61, attrs={"prompt_version": "v2.4"}
    )
    many(
        observe_project,
        refunds,
        100,
        92,
        started_at=LAST_WEEK,
        attrs={"prompt_version": "v2.3"},
    )
    after = many(
        observe_project,
        refunds,
        40,
        24,
        started_at=LAST_WEEK,
        attrs={"prompt_version": "v2.4"},
    )
    kept = {f.unit_id for f in now_facts}
    kept_after = {f.unit_id for f in after}
    fake_scope(
        monkeypatch, lambda window: kept if window[1] > WINDOW[0] else kept_after
    )
    first = cards(observe_project, unit_ids=kept, filters=PROMPT_FILTER)["cards"][0]
    assert (
        first["filtered_note"] == "Filtered to Prompt v2.4 only, so there is no before"
    )
    assert first["value"]["before"] is None
    assert first["title"] == "Refund status"


def test_a_version_filter_holds_one_value_to_name_a_release():
    assert changes._pinned_versions(PROMPT_FILTER) == {"v2.4"}
    assert changes._pinned_versions(FILTER) == {"v2.4"}
    two = [
        {
            "column_id": "prompt_version",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["v2.3", "v2.4"],
            },
        }
    ]
    assert changes._pinned_versions(two) == set()
    assert changes._release_kept({"name": "Prompt v2.4", "version": "v2.4"}, {"v2.4"})
    assert changes._release_kept({"name": "v2.4", "version": ""}, {"v2.4"})
    assert not changes._release_kept({"name": "v2.5", "version": ""}, {"v2.4"})
    assert not changes._release_kept(None, {"v2.4"})


def test_no_cards_without_topics(observe_project):
    live(observe_project)
    assert cards(observe_project) == {"hero_id": None, "cards": []}


def test_filters_that_keep_no_unit_read_no_cards(observe_project, monkeypatch):
    # An attribute no session carries narrows to no unit, in every window:
    # the change cards read empty instead of failing.
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 100, 61, user_id="u1")
    many(observe_project, refunds, 100, 92, started_at=LAST_WEEK, user_id="u2")
    fake_scope(monkeypatch, lambda window: set())

    result = cards(observe_project, unit_ids=set(), filters=FILTER)

    assert result == {"hero_id": None, "cards": []}


# ── Which units carry a prompt release ──────────────────────────────────────
def test_a_prompt_release_names_its_prompt_version():
    version = release_attribution.prompt_version
    assert version("Prompt v2.4") == "v2.4"
    meta = {"component": "prompt", "version": "v2.4-rc"}
    assert version("Prompt v2.4", meta) == "v2.4-rc"
    # Another component's version is not a prompt version.
    assert version("Agent 1.9", {"component": "code", "version": "1.9"}) == ""
    assert version("Agent 1.9") == ""
    assert version("Prompt vivid") == ""


def test_a_prompt_release_is_read_on_the_units_by_its_prompt_version(
    observe_project,
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 40, 20, attrs={"prompt_version": "v2.4"})
    many(observe_project, refunds, 30, 27, attrs={"prompt_version": "v2.3"})
    population = release_attribution._Population(observe_project, "want", WINDOW)
    release = {
        "id": "m1",
        "name": "Prompt v2.4",
        "at": NOW - timedelta(days=3),
        "version": "v2.4",
    }
    on, off = population.sides(release)
    assert population.facts.filter(on).count() == 40
    assert population.facts.filter(off).count() == 30
    # A version no unit carries: the units after the release, against those
    # before it.
    unseen = {**release, "id": "m2", "version": "v9"}
    on, off = population.sides(unseen)
    assert population.facts.filter(on).count() == 70
    assert population.facts.filter(off).count() == 0


def test_a_release_gap_reads_both_sides_at_once(
    observe_project, django_assert_num_queries
):
    """Both sides' units and measure come from one read of the topic's
    units: the same counts and measures.value() each side's own reads of its
    facts give."""
    from tracer.services.topics import measures

    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    others = topic(observe_project, "Delivery")
    many(observe_project, refunds, 40, 20, attrs={"prompt_version": "v2.4"})
    many(observe_project, refunds, 30, 27, attrs={"prompt_version": "v2.3"})
    many(observe_project, refunds, 5, 5, attrs={})
    many(observe_project, others, 35, 1, attrs={"prompt_version": "v2.4"})
    population = release_attribution._Population(observe_project, "want", WINDOW)
    release = {
        "id": "m1",
        "name": "Prompt v2.4",
        "at": NOW - timedelta(days=3),
        "version": "v2.4",
    }
    # Read by the prompt version it names, and one no unit carries: by time.
    by_time = {**release, "id": "m2", "version": "v9"}
    topic_id = str(refunds.id)
    facts = population.topic_facts(topic_id)
    units = population.topic_units(topic_id)
    for marker in (release, by_time):
        on, off = population.sides(marker)
        joined = population.sides(marker, "fact__")
        for measure_id in ("resolution_rate", "ended_badly"):
            with django_assert_num_queries(1):
                found = release_attribution._sides(units, *joined, measure_id)
            expected = {
                side: (kept.count(), measures.value(measure_id, kept))
                for side, kept in ((1, facts.filter(on)), (0, facts.filter(off)))
                if kept.count()
            }
            assert found == expected
        if marker is release:
            assert {side: n for side, (n, _) in found.items()} == {1: 40, 0: 30}

    def gap(topic_id, marker=release):
        return release_attribution._rate_gap(
            population, topic_id, marker, "resolution_rate"
        )

    # 50% on the release against 90% off it: 40 points worse.
    assert gap(topic_id) == "rate_gap"
    # Every unit on one side, or no units at all: no rule.
    assert gap(str(others.id)) is None
    assert gap(str(uuid.uuid4())) is None


def test_a_topics_attribution_under_way_is_waited_for(
    observe_project, monkeypatch, django_capture_on_commit_callbacks
):
    """A topic page starts the attribution beside its filters' read; its own
    parts then wait for that answer rather than read it again."""
    live(observe_project)
    found = [{"id": "m1", "name": "Prompt v2.4", "at": NOW - timedelta(days=3)}]
    answer = [{**found[0], "attributed": True, "rule": "rate_gap"}]
    monkeypatch.setattr(release_attribution, "markers_in", lambda *args: found)
    topic_id = str(uuid.uuid4())
    evaluated = []

    def evaluate(*args):
        evaluated.append(args)
        return answer

    monkeypatch.setattr(release_attribution, "_evaluate", evaluate)
    start, end = release_attribution._bounds(WINDOW)
    key = release_attribution._attribution_key(
        observe_project, "want", topic_id, "resolution_rate", start, end, found
    )
    cache.set(f"{key}:running", 1, 60)

    def sleep(seconds):
        # The other read keeps its answer, then lifts its mark.
        cache.set(key, {"items": answer, "at": read_at, "degraded": ["part"]}, 60)
        cache.delete(f"{key}:running")

    read_at = time.time() - 300
    monkeypatch.setattr(release_attribution.clock, "sleep", sleep)

    def attributed():
        return release_attribution.attribute(
            observe_project,
            "want",
            topic_id,
            window=WINDOW,
            measure_id="resolution_rate",
        )

    # The page it is shown on is as old as it is, and short of the same part.
    with freshness.building() as page:
        assert attributed() == answer
    assert (page.since, page.degraded) == (read_at, ["part"])
    assert evaluated == []
    # Read when nobody else does, once, and the mark lifted.
    cache.delete(key)
    assert attributed() == attributed() == answer
    assert len(evaluated) == 1
    assert cache.get(f"{key}:running") is None
    # Again once a job has moved sessions between topics, and that can be read.
    with django_capture_on_commit_callbacks(execute=True):
        analytics.note_moved(observe_project)
        assert attributed() == answer
        assert len(evaluated) == 1
    assert attributed() == answer
    assert len(evaluated) == 2


def test_an_eval_measure_names_no_release_while_its_eval_changed(
    observe_project, monkeypatch
):
    """With Measure = an eval whose definition changed inside the days read
    (Tone v4), a release's units are scored by two rulers, so no release is
    named for the eval's own step; another eval, or a rate, reads as before."""
    found = [{"id": "m1", "name": "Prompt v2.4", "at": NOW - timedelta(days=3)}]
    monkeypatch.setattr(release_attribution, "markers_in", lambda *args: found)

    def collect(project, start, end, kinds=None):
        assert kinds == {"eval"}
        return {"events": [{"kind": "eval", "diff": {"config_id": "ABC-1"}}]}

    monkeypatch.setattr(release_attribution.why_events, "collect", collect)
    evaluated = []

    def evaluate(*args):
        evaluated.append(args)
        return [{**found[0], "attributed": True, "rule": "rate_gap"}]

    monkeypatch.setattr(release_attribution, "_evaluate", evaluate)
    unread = [{**found[0], "attributed": False, "rule": None}]
    tone = "eval:abc-1"
    one = release_attribution.attribute(
        observe_project, "want", str(uuid.uuid4()), window=WINDOW, measure_id=tone
    )
    assert one == unread
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    many = release_attribution.attribute_many(
        observe_project, "want", ids, window=WINDOW, measure_id=tone
    )
    assert many == {ids[0]: unread, ids[1]: unread}
    assert evaluated == []
    assert not release_attribution._eval_changed(observe_project, "eval:xyz", *WINDOW)
    assert not release_attribution._eval_changed(
        observe_project, "resolution_rate", *WINDOW
    )


def test_a_topics_releases_are_attributed_at_once(observe_project, monkeypatch):
    """Each of the newest releases is read on its own (its units, then its
    sides), so they are read at once; the answer is each release's own, in
    the releases' order."""
    from tracer.services.topics import analytics

    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 40, 20, attrs={"prompt_version": "v2.4"})
    many(observe_project, refunds, 30, 27, attrs={"prompt_version": "v2.3"})
    population = release_attribution._Population(observe_project, "want", WINDOW)
    found = [
        {"id": "m0", "name": "Prompt v2.2", "at": NOW - timedelta(days=6)},
        {"id": "m1", "name": "Prompt v2.4", "at": NOW - timedelta(days=3)},
        {"id": "m2", "name": "Prompt v2.5", "at": NOW - timedelta(days=1)},
    ]
    for release, version in zip(found, ("v2.2", "v2.4", "v2.5"), strict=True):
        release["version"] = version
    real = analytics.prefetch
    batches: list[int] = []

    def counted(calls, **kwargs):
        batches.append(len(calls))
        real(calls, **kwargs)

    monkeypatch.setattr(analytics, "prefetch", counted)
    monkeypatch.setattr(release_attribution, "ATTRIBUTE_NEWEST", 2)

    items = release_attribution._evaluate(
        population, str(refunds.id), found, "resolution_rate"
    )

    # The newest two, at once; the oldest is not evaluated.
    assert batches == [2]
    assert [(item["id"], item["rule"]) for item in items] == [
        ("m0", None),
        ("m1", "rate_gap"),
        ("m2", None),
    ]
    assert [item["attributed"] for item in items] == [False, True, False]


V24, V23 = {"prompt_version": "v2.4"}, {"prompt_version": "v2.3"}
RELEASE = {
    "id": "m1",
    "name": "Prompt v2.4",
    "at": NOW - timedelta(days=3),
    "version": "v2.4",
}


@pytest.mark.parametrize("limit", [10_000, 1], ids=["few vote", "many vote"])
def test_a_release_gap_on_votes_needs_enough_of_them_on_both_sides(
    observe_project, monkeypatch, limit
):
    """The rate is of the few votes, and so are the 30 units each side needs:
    a hundred sessions with three votes tell nothing of a release."""
    from tracer.services.topics import measures

    monkeypatch.setattr(analytics, "HOLDERS_MAX_UNITS", limit)
    live(observe_project)
    # On the release and off it: units, and how they voted.
    down, up = {"thumbs_down": True}, {"thumbs_down": False}
    sides = {
        "Refund status": (40, [down] * 30, 35, [up] * 30),
        "Few votes": (100, [down] * 3, 100, [up] * 2),
        "One short off it": (30, [down] * 30, 35, [up] * 29),
        "One short on it": (35, [down] * 29, 30, [up] * 30),
        "Better on it": (30, [up] * 30, 30, [down] * 30),
        "No vote off it": (30, [down] * 30, 30, []),
        "Seven points": (30, [down] * 7 + [up] * 23, 30, [down] * 5 + [up] * 25),
        "Ten points": (30, [down] * 8 + [up] * 22, 30, [down] * 5 + [up] * 25),
    }
    topics = {}
    for name, (n_on, on, n_off, off) in sides.items():
        topics[name] = topic(observe_project, name)
        for version, n, votes in ((V24, n_on, on), (V23, n_off, off)):
            for vote in [*votes, *[{}] * (n - len(votes))]:
                fact(observe_project, topics[name], attrs={**version, **vote})
    population = release_attribution._Population(observe_project, "want", WINDOW)

    def gap(name, measure_id):
        return release_attribution._rate_gap(
            population, str(topics[name].id), RELEASE, measure_id
        )

    worse = {"Refund status", "Ten points"}
    for measure_id in ("thumbs_down_rate", "attr:thumbs_down"):
        found = {name for name in sides if gap(name, measure_id) == "rate_gap"}
        assert found == worse, measure_id
    # The same two sides as each one's own reads of its facts.
    on, off = population.sides(RELEASE)
    for name, (n_on, _, n_off, _) in sides.items():
        facts = population.topic_facts(str(topics[name].id))
        assert (facts.filter(on).count(), facts.filter(off).count()) == (n_on, n_off)
        if name in worse:
            down_on, down_off = (
                measures.value("attr:thumbs_down", facts.filter(side))
                for side in (on, off)
            )
            assert down_on - down_off >= release_attribution.RATE_GAP_POINTS


def test_a_numeric_attribute_is_not_compared_as_a_rate(observe_project):
    """The project's catalog knows tokens is a number: a release is judged on
    the default rate, not on 500 tokens read as 500 points."""
    from tracer.services.topics import measures

    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 40, 30, attrs={**V24, "tokens": 1000.0})
    many(observe_project, refunds, 40, 30, attrs={**V23, "tokens": 1500.0})
    population = release_attribution._Population(observe_project, "want", WINDOW)

    assert measures.describe(observe_project, "attr:tokens", "want")["unit"] == "score"
    assert (
        release_attribution._rate_measure(observe_project, "want", "attr:tokens")
        == release_attribution.DEFAULT_RATE_MEASURE
    )
    assert (
        release_attribution._rate_measure(observe_project, "want", "attr:thumbs_down")
        == "attr:thumbs_down"
    )
    # Both sides resolve 75%: no rate gap, though tokens differ by 500.
    found = release_attribution._rate_gap(
        population, str(refunds.id), RELEASE, "attr:tokens"
    )
    assert found != "rate_gap"


def test_both_sides_of_a_release_read_the_same_votes(observe_project):
    """Outside a page, whose attribute it is then, a topic's votes are the
    ones most of its units hold: never one attribute set against another."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    many(observe_project, refunds, 40, 40, attrs={**V24, "thumbs_down": True})
    many(observe_project, refunds, 35, 35, attrs={**V23, "annotation.thumbs": False})
    population = release_attribution._Population(observe_project, "want", WINDOW)
    found = release_attribution._rate_gap(
        population, str(refunds.id), RELEASE, "thumbs_down_rate"
    )
    assert found is None


def test_the_units_of_a_release_are_found_before_the_topics_read_it(
    observe_project, monkeypatch
):
    """Many topics are read at once, and each needs them: found once, first."""
    live(observe_project)
    names = ("Refund status", "Delivery", "Billing")
    topics = [topic(observe_project, name) for name in names]
    for owner, resolved in zip(topics, (20, 40, 10), strict=True):
        many(observe_project, owner, 40, resolved, attrs=V24)
        many(observe_project, owner, 30, 27, attrs=V23)
    found = [{**RELEASE, "id": "m0", "at": NOW - timedelta(days=6)}, RELEASE]
    monkeypatch.setattr(release_attribution, "markers_in", lambda *args: found)
    done: list = []
    read_basis = release_attribution._Population._read_basis
    evaluate = release_attribution._evaluate

    def basis(self, marker):
        done.append("units")
        return read_basis(self, marker)

    def rule(population, topic_id, *args):
        done.append(topic_id)
        return evaluate(population, topic_id, *args)

    monkeypatch.setattr(release_attribution._Population, "_read_basis", basis)
    monkeypatch.setattr(release_attribution, "_evaluate", rule)
    ids = [str(row.id) for row in topics]
    of = {"window": WINDOW, "measure_id": "resolution_rate"}
    many_of = release_attribution.attribute_many(observe_project, "want", ids, **of)
    assert done == ["units", "units", *ids]
    rules = {tid: [item["rule"] for item in items] for tid, items in many_of.items()}
    assert rules == {
        ids[0]: ["rate_gap"] * 2,
        ids[1]: [None] * 2,
        ids[2]: ["rate_gap"] * 2,
    }
    # Kept a topic at a time, as each one's own page reads it.
    done.clear()
    for topic_id in ids:
        alone = release_attribution.attribute(observe_project, "want", topic_id, **of)
        assert alone == many_of[topic_id]
    assert done == []
