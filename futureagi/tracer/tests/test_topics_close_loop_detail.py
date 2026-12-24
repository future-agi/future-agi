"""What a topic page's Close the loop reads from the page (E10):

- why the suggested goal is where it is (``goal_why``), in the words the
  change cards' tooltips use too (``changes.rate_goal_why``);
- the falls-short lens's goal on the units a day (``count_goal``);
- how many of the topic's units logged an error (``errors``), for the
  "N with errors" line;
- a cheaper model already serving a well-served, high-volume request as
  well (``route``), for the Cheaper model step.

Facts and assignments are written straight to the store's tables, as in
``test_topics_topic_page_1_detail_service``; only the changes module is
read, so every other number comes from the page's own reading.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.services.topics import analytics, changes, topic_detail
from tracer.tests.test_topics_topic_page_1_detail_service import (
    REAL_OPTIONAL,
    add_facts,
    make_topic,
    read,
    seed_drop,
)

pytestmark = pytest.mark.django_db


def with_changes(name):
    return REAL_OPTIONAL(name) if name == "changes" else None


@pytest.fixture(autouse=True)
def changes_only(monkeypatch):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)


@pytest.fixture
def config(observe_project):
    return TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.LIVE
    )


# ─── Why the goal ────────────────────────────────────────────────────────────
def test_a_goal_back_before_a_drop_names_the_level_and_the_window(
    observe_project, config
):
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    result = read(observe_project, refunds)

    assert result["goal"] == pytest.approx(0.8)
    # In the overview's words, so both views give one reason.
    assert result["goal_why"] == "the 80% of the week before"


def test_with_no_compare_the_reason_names_the_period_the_goal_reads(
    observe_project, config
):
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    result = read(observe_project, refunds, compare="none")

    assert result["goal_why"] == "the 80% of the 7 days before"


@pytest.mark.parametrize(
    ("days", "words"),
    [
        (1, "of the same day last week"),
        (3, "of the same 3 days last week"),
        (7, "of the week before"),
    ],
)
def test_a_short_window_names_the_same_span_last_week(days, words):
    # A day on the 7 days before is set against the same day a week earlier
    # ("Same day last week"), so the reason names that, not "the period
    # before", on the topic page and on the overview's cards alike.
    end = timezone.now()
    window = (end - timedelta(days=days), end)
    compared = analytics.compare_window(None, window, "prev7")
    ctx = SimpleNamespace(compare="prev7", window=window, cw=compared)

    assert changes.goal_before_words(window, compared) == words
    assert topic_detail._goal_before(ctx, changes) == words


def test_a_goal_up_to_the_average_says_so(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(
        observe_project,
        refunds,
        40,
        outcome=lambda i: "resolved" if i < 20 else "unresolved",
    )
    add_facts(
        observe_project,
        None,
        60,
        outcome=lambda i: "resolved" if i < 50 else "unresolved",
    )

    result = read(observe_project, refunds)

    assert result["goal"] == pytest.approx(0.7)
    assert result["goal_why"] == "the average across all sessions: 70%"
    assert result["goal_behind"] is True


def test_a_healthy_topic_gets_a_goal_a_step_on_from_today(observe_project, config):
    # 60% resolved against 42% across all sessions: ahead already, so the
    # goal is the next step, never a number under what it does today.
    orders = make_topic(observe_project, "Track an order")
    add_facts(
        observe_project,
        orders,
        40,
        outcome=lambda i: "resolved" if i < 24 else "unresolved",
    )
    add_facts(
        observe_project,
        None,
        60,
        outcome=lambda i: "resolved" if i < 18 else "unresolved",
    )

    result = read(observe_project, orders)

    assert result["goal"] == pytest.approx(0.65)
    assert result["goal_why"] == (
        "a step up from today's 60%, already no worse than the 42% across all sessions"
    )
    # Under its goal, and doing well: the page watches it for a drop.
    assert result["goal_behind"] is False


def test_a_topic_that_always_resolves_has_no_goal_to_suggest(observe_project, config):
    orders = make_topic(observe_project, "Track an order")
    add_facts(observe_project, orders, 40)

    result = read(observe_project, orders)

    assert result["goal"] is None
    assert result["goal_why"] is None
    assert result["goal_behind"] is None


def test_the_reason_rounds_down_to_the_goal_from_the_level_before():
    why = changes.rate_goal_why(0.61, 0.92, 0.8, True, before="before Prompt v2.4")

    assert changes.rate_goal(0.61, 0.92, 0.8, True) == pytest.approx(0.9)
    assert why == "just under the 92% before Prompt v2.4"


def test_a_lower_is_better_reason_points_the_other_way():
    # Escalation went from 10% to 30%: the goal is back down to 10%.
    assert changes.rate_goal_why(0.3, 0.1, 0.2, False) == (
        "the 10% of the period before"
    )
    assert changes.rate_goal_why(0.1, 0.1, 0.3, False) == (
        "a step down from today's 10%, already no worse than the 30% across "
        "all sessions"
    )
    assert changes.rate_goal_why(None, 0.1, 0.3, False) is None


def test_the_reason_says_when_the_goal_is_past_the_level_it_stands_on():
    # The 63% average rounds down to 60%, under today's 61%: a step on.
    assert changes.rate_goal(0.61, None, 0.63, True) == pytest.approx(0.65)
    assert changes.rate_goal_why(0.61, None, 0.63, True) == (
        "just past the average across all sessions: 63%"
    )
    # A drop from 64.6% to 59.6% rounds down to the 60% it reads today: the
    # goal is the 65% it read before.
    assert changes.rate_goal(0.596, 0.6461, None, True) == pytest.approx(0.65)
    assert changes.rate_goal_why(0.596, 0.6461, None, True) == (
        "the 65% of the period before"
    )


# ─── The falls-short lens counts ─────────────────────────────────────────────
def test_the_falls_short_goal_is_on_the_units_a_day(observe_project, config):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(observe_project, failed, 70, outcome="unresolved")
    add_facts(observe_project, failed, 70, days_ago=9, outcome="unresolved")

    result = read(observe_project, failed)

    assert result["goal"] is None
    goal = result["count_goal"]
    assert goal["now"] == pytest.approx(10)
    assert goal["previous"] == pytest.approx(10)
    # Not grown: a 30% cut to start from.
    assert goal["goal"] == 7
    assert goal["why"] == (
        "a starting goal Topics suggests, 30% under today (10 a day). "
        "Set your own any time"
    )


def test_a_falls_short_topic_that_grew_goes_back_to_the_level_before(
    observe_project, config
):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(observe_project, failed, 140, outcome="unresolved")
    add_facts(observe_project, failed, 70, days_ago=9, outcome="unresolved")
    add_facts(observe_project, failed, 1, days_ago=20, outcome="unresolved")

    result = read(observe_project, failed)

    goal = result["count_goal"]
    assert goal["now"] == pytest.approx(20)
    assert goal["goal"] == 10
    assert goal["why"] == "the level of the week before: 10 a day"


def test_no_count_goal_on_a_topic_with_one_a_day(observe_project, config):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(observe_project, failed, 7, outcome="unresolved")

    assert read(observe_project, failed)["count_goal"] is None


def test_no_count_goal_on_a_want_topic(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    assert read(observe_project, refunds)["count_goal"] is None


# ─── Errors ──────────────────────────────────────────────────────────────────
def test_errors_count_the_units_that_logged_one(observe_project, config):
    """The line sits beside Error Feed: a unit the reading judged to fall short,
    where nothing failed, is not one Error Feed has."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 5, failure_present=True)
    add_facts(
        observe_project,
        refunds,
        4,
        failure_present=True,
        metrics={"error_count": 0},
    )
    add_facts(observe_project, refunds, 3, metrics={"error_count": 2})
    add_facts(observe_project, refunds, 12)

    assert read(observe_project, refunds)["errors"] == 3


def test_no_error_count_without_units(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")

    assert read(observe_project, refunds)["errors"] is None


# ─── A cheaper route ─────────────────────────────────────────────────────────
def seed_route(project, topic, *, mini_resolved=30):
    """60 units of the topic: 30 on a big model at $0.20, 30 on a mini at
    $0.05 (``mini_resolved`` of them resolved), beside 40 other units."""
    add_facts(
        project,
        topic,
        30,
        attrs={"model": "big-model"},
        metrics={"cost_usd": 0.2},
    )
    add_facts(
        project,
        topic,
        30,
        outcome=lambda i: "resolved" if i < mini_resolved else "unresolved",
        attrs={"model": "mini-model"},
        metrics={"cost_usd": 0.05},
    )
    add_facts(project, None, 40)


def test_a_well_served_big_request_has_a_cheaper_route(observe_project, config):
    orders = make_topic(observe_project, "Track an order")
    seed_route(observe_project, orders)

    route = read(observe_project, orders)["route"]

    assert route["model"] == "mini-model"
    assert route["cost"] == pytest.approx(0.125)
    assert route["routed_cost"] == pytest.approx(0.05)
    assert route["saving"] == pytest.approx(0.6)
    assert route["resolution"] == pytest.approx(1.0)
    assert route["model_units"] == 30
    assert route["model_resolution"] == pytest.approx(1.0)
    assert route["guard"] == pytest.approx(0.98)


def test_no_route_for_a_saving_by_chance(observe_project, config):
    orders = make_topic(observe_project, "Track an order")
    # The mini costs $0.19 against the big model's $0.20: 2.6% less on the
    # topic's $0.195 a unit, under the 20% a route needs.
    add_facts(
        observe_project,
        orders,
        30,
        attrs={"model": "big-model"},
        metrics={"cost_usd": 0.2},
    )
    add_facts(
        observe_project,
        orders,
        30,
        attrs={"model": "mini-model"},
        metrics={"cost_usd": 0.19},
    )
    add_facts(observe_project, None, 40)

    assert read(observe_project, orders)["route"] is None


def test_no_route_when_the_cheaper_model_resolves_less(observe_project, config):
    orders = make_topic(observe_project, "Track an order")
    # The mini resolves 27 of 30 (90%), well under the topic's level.
    seed_route(observe_project, orders, mini_resolved=27)

    assert read(observe_project, orders)["route"] is None


def test_no_route_for_a_topic_that_is_not_well_served(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    assert read(observe_project, refunds)["route"] is None


def test_no_route_on_the_falls_short_lens(observe_project, config):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    seed_route(observe_project, failed)

    assert read(observe_project, failed)["route"] is None
