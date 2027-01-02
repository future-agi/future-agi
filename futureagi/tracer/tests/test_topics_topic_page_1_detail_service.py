"""A live topic's page as a service: tracer.services.topics.topic_detail.

Facts and assignments are written straight to the store's tables, and the
other chunks' modules (analytics, measures, stats, split, release
attribution, changes) are switched off through ``topic_detail._optional``
unless a test hands one in, so every number here comes from the page's own
reading:

- metrics: a pct delta is in points, a count or usd delta is relative;
  Ended badly only on falls-short topics, the measure cell left out when it
  is Ended badly; Users or Callers; escalated moves by its rate in points;
  a move is significant only on 30 or more units;
- sub-topics are worse at 10 points on 30 or more units; a topic of the
  other lens is "high" at twice its usual share and 10% or more;
- the page names its compare window and its series' 14 days; a rate's goal
  is the change cards' (back before a drop, else up to the project's
  average, which the page also sends), with no compare read against the
  period before as the cards do, which the filters are resolved over too;
  no goal on the falls-short lens, whose cards count;
- signals are {} when every fact was read without a model;
- incidence cards divide by every unit in scope with the value, never the
  topic's own, never call out Other, bucket numbers and fold long tails;
- auto-picked cards skip model and provider;
- the alert says whether it is on, muted, or off with its hidden topic;
- story_of, and the page still opening without the optional modules.
"""

from __future__ import annotations

import sys
import types
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from tracer.models.monitor import UserAlertMonitor
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicConfigStatus,
    TopicSessionFact,
    TopicStatus,
)
from tracer.services.topics import alerts, stats, topic_detail

pytestmark = pytest.mark.django_db

OPTIONAL = (
    "analytics",
    "measures",
    "stats",
    "split",
    "release_attribution",
    "changes",
)
# The real lazy import, before any test swaps it.
REAL_OPTIONAL = topic_detail._optional


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    """No optional module: the page reads everything itself."""
    monkeypatch.setattr(topic_detail, "_optional", lambda name: None)


@pytest.fixture
def config(observe_project):
    return TopicConfig.objects.create(
        project=observe_project, enabled=True, status=TopicConfigStatus.LIVE
    )


def make_topic(project, name, lens="want", **fields) -> Topic:
    return Topic.objects.create(project=project, lens=lens, name=name, **fields)


def window(days=7):
    end = timezone.now()
    return end - timedelta(days=days), end


def add_facts(
    project,
    topic,
    n,
    *,
    days_ago=1.0,
    outcome="resolved",
    user_id="",
    attrs=None,
    signals=None,
    metrics=None,
    reading_mode="model",
    failure_present=False,
    sub_topic=None,
    lens=None,
    unit="sessions",
):
    """``n`` readings ``days_ago`` days back, each sorted into ``topic``
    (None: read, but in no topic) on ``lens`` (the topic's by default)."""
    at = timezone.now() - timedelta(days=days_ago)
    facts = [
        TopicSessionFact(
            project=project,
            unit=unit,
            unit_id=str(uuid.uuid4()),
            user_id=user_id if not callable(user_id) else user_id(i),
            started_at=at,
            last_seen_at=at,
            summary="Asked where a refund is",
            lens_readings={},
            outcome=outcome if not callable(outcome) else outcome(i),
            sentiment=None,
            feeling="",
            failure_present=failure_present,
            failure_mode="",
            signals=dict(signals or {}),
            no_tool=False,
            silent_failure=False,
            language="",
            quotes=[],
            broke_turn=None,
            metrics=dict(metrics or {}),
            attrs=(attrs(i) if callable(attrs) else dict(attrs or {})),
            evals={},
            embeddings={},
            embed_model="hash-v1",
            reading_mode=reading_mode,
            reads=1,
            read_at=at,
        )
        for i in range(n)
    ]
    TopicSessionFact.objects.bulk_create(facts)
    if topic is not None or lens is not None:
        assign(project, facts, topic, lens=lens, sub_topic=sub_topic)
    return facts


def assign(project, facts, topic, *, lens=None, sub_topic=None):
    TopicAssignment.objects.bulk_create(
        [
            TopicAssignment(
                project=project,
                lens=lens or topic.lens,
                fact=fact,
                unit_id=fact.unit_id,
                started_at=fact.started_at,
                topic=topic,
                sub_topic=sub_topic,
                distance=0.1,
                assigned_by="centroid",
                taxonomy_version=1,
            )
            for fact in facts
        ]
    )


def read(project, topic, *, compare="prev7", measure_id=None, unit_ids=None):
    return topic_detail.detail(
        project,
        topic,
        window=window(),
        compare=compare,
        measure_id=measure_id or topic_detail.default_measure(topic.lens),
        unit_ids=unit_ids,
    )


def metric(result, metric_id):
    return next(m for m in result["metrics"] if m["id"] == metric_id)


# ─── Metrics ─────────────────────────────────────────────────────────────────
def test_pct_deltas_are_points_and_counts_and_money_are_relative(
    observe_project, config
):
    refunds = make_topic(observe_project, "Refund status")
    # This week: 40 units, half resolved, $0.20 each.
    add_facts(
        observe_project,
        refunds,
        40,
        outcome=lambda i: "resolved" if i < 20 else "unresolved",
        metrics={"cost_usd": 0.2},
    )
    # Last week: 40 units, 32 resolved, $0.10 each.
    add_facts(
        observe_project,
        refunds,
        40,
        days_ago=9,
        outcome=lambda i: "resolved" if i < 32 else "unresolved",
        metrics={"cost_usd": 0.1},
    )

    result = read(observe_project, refunds)

    measure = metric(result, "measure")
    assert measure["unit"] == "pct"
    assert measure["value"] == pytest.approx(0.5)
    assert measure["previous"] == pytest.approx(0.8)
    assert measure["delta"] == pytest.approx(-0.3)
    assert measure["significant"] is True
    assert measure["why_metric"] == "resolution_rate"
    sessions = metric(result, "sessions")
    assert sessions["value"] == 40
    assert sessions["delta"] == pytest.approx(0.0)
    cost = metric(result, "cost_per_session")
    assert cost["unit"] == "usd"
    assert cost["delta"] == pytest.approx(1.0)
    assert cost["label"] == "Cost per session"


def test_the_built_in_reading_counts_the_facts_it_is_over(observe_project, config):
    """As the measures module's own: a feeling, a cost or a sentiment only some
    sessions have is over those, an outcome over every one."""
    facts = TopicSessionFact.objects.filter(project=observe_project)
    add_facts(observe_project, None, 12)
    add_facts(observe_project, None, 3, metrics={"cost_usd": 0.2, "latency_ms": 900})
    rows = list(facts.order_by("id"))
    for index, fact in enumerate(rows[:5]):
        fact.feeling = "frustrated" if index < 2 else "neutral"
        fact.sentiment = 4
        fact.save(update_fields=["feeling", "sentiment"])
    for measure_id, expected in {
        "resolution_rate": (1.0, 15),
        "frustrated_share": (0.4, 5),
        "sentiment_avg": (4.0, 5),
        "cost_per_session": (pytest.approx(0.2), 3),
        "latency_p50": (900.0, 3),
    }.items():
        assert topic_detail.measure_reading(measure_id, facts) == expected, measure_id


def test_no_compare_sends_no_previous_or_delta(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 5)
    add_facts(observe_project, refunds, 5, days_ago=9)

    result = read(observe_project, refunds, compare="none")

    for cell in result["metrics"]:
        assert cell["previous"] is None
        assert cell["delta"] is None
        assert cell["significant"] is False


@pytest.mark.parametrize(
    ("lens", "measure_id", "ids"),
    [
        (
            "want",
            "resolution_rate",
            ["sessions", "measure", "users", "escalated", "cost_per_session"],
        ),
        (
            "short",
            "ended_badly",
            ["sessions", "ended_badly", "users", "escalated", "cost_per_session"],
        ),
        (
            "short",
            "resolution_rate",
            [
                "sessions",
                "ended_badly",
                "measure",
                "users",
                "escalated",
                "cost_per_session",
            ],
        ),
    ],
)
def test_ended_badly_only_on_falls_short_and_never_twice(
    observe_project, config, lens, measure_id, ids
):
    topic = make_topic(observe_project, "Said done but tool failed", lens=lens)
    add_facts(observe_project, topic, 3)

    result = read(observe_project, topic, measure_id=measure_id)

    assert [m["id"] for m in result["metrics"]] == ids


def test_escalated_moves_by_its_rate_in_points(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(
        observe_project,
        refunds,
        40,
        outcome=lambda i: "escalated" if i < 10 else "resolved",
    )
    add_facts(
        observe_project,
        refunds,
        40,
        days_ago=9,
        outcome=lambda i: "escalated" if i < 2 else "resolved",
    )

    escalated = metric(read(observe_project, refunds), "escalated")

    assert escalated["value"] == 10
    assert escalated["unit"] == "count"
    assert escalated["delta_unit"] == "pct"
    assert escalated["delta"] == pytest.approx(0.25 - 0.05)
    assert escalated["hint"] == "25% of this topic"
    assert escalated["why_metric"] == "escalation_rate"


def test_a_topic_new_in_the_window_has_no_escalated_before(observe_project, config):
    """Nothing before the window: Escalated has no count to compare with,
    so the page says New there as on the other counts."""
    fresh = make_topic(observe_project, "Cancel subscription")
    add_facts(
        observe_project,
        fresh,
        12,
        outcome=lambda i: "escalated" if i < 3 else "resolved",
    )

    result = read(observe_project, fresh)
    escalated = metric(result, "escalated")

    assert escalated["value"] == 3
    assert escalated["previous"] is None
    assert escalated["delta"] is None
    assert metric(result, "sessions")["previous"] is None


def test_users_are_callers_on_a_voice_project(observe_project, config):
    observe_project.source = "simulator"
    observe_project.save(update_fields=["source"])
    calls = make_topic(observe_project, "Booking")
    add_facts(observe_project, calls, 4, user_id=lambda i: f"caller-{i % 2}")

    result = read(observe_project, calls)

    users = metric(result, "users")
    assert users["label"] == "Callers"
    assert users["value"] == 2
    assert result["unit_label"] == {"one": "call", "many": "calls"}
    assert metric(result, "sessions")["label"] == "Calls"


def test_users_are_developers_on_a_project_of_runs(observe_project, config):
    config.unit = "traces"
    config.save(update_fields=["unit"])
    lint = make_topic(observe_project, "Fix lint errors")
    add_facts(observe_project, lint, 4, unit="traces", user_id=lambda i: f"dev-{i}")

    result = read(observe_project, lint)

    assert result["unit_label"] == {"one": "run", "many": "runs"}
    assert metric(result, "users")["label"] == "Developers"


def test_small_samples_never_move(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 10, outcome="unresolved")
    add_facts(observe_project, refunds, 10, days_ago=9, outcome="resolved")

    measure = metric(read(observe_project, refunds), "measure")

    assert measure["delta"] == pytest.approx(-1.0)
    assert measure["significant"] is False


def test_no_change_of_money_is_called_one(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 60, metrics={"cost_usd": 0.2})
    add_facts(observe_project, refunds, 60, days_ago=9, metrics={"cost_usd": 0.1})

    result = read(observe_project, refunds)
    cost = metric(result, "cost_per_session")

    # Twice as much, and nothing tests it against chance.
    assert cost["delta"] == pytest.approx(1.0)
    assert cost["significant"] is False
    # Nor as the page's own measure, on its row and its cell.
    result = read(observe_project, refunds, measure_id="cost_per_session")
    measure = metric(result, "measure")
    assert measure["delta"] == pytest.approx(1.0)
    assert measure["significant"] is False
    assert result["topic"]["measure"]["q"] is None


# ─── Compare window, goal and words ──────────────────────────────────────────
def with_changes(name):
    """Only the change cards' goal rule; every other module stays out."""
    return REAL_OPTIONAL(name) if name == "changes" else None


def seed_drop(project, topic):
    """This week the topic resolves 20 of 40 beside 60 other units (50
    resolved), so the project reads 70%; the week before, 32 of 40."""
    add_facts(
        project, topic, 40, outcome=lambda i: "resolved" if i < 20 else "unresolved"
    )
    add_facts(
        project,
        topic,
        40,
        days_ago=9,
        outcome=lambda i: "resolved" if i < 32 else "unresolved",
    )
    add_facts(
        project, None, 60, outcome=lambda i: "resolved" if i < 50 else "unresolved"
    )


def test_the_goal_is_back_to_the_level_before_a_drop(
    observe_project, config, monkeypatch
):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    result = read(observe_project, refunds)

    assert result["measure_average"] == pytest.approx(0.7)
    assert result["goal"] == pytest.approx(0.8)


def test_with_no_compare_the_goal_reads_the_period_before(
    observe_project, config, monkeypatch
):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    result = read(observe_project, refunds, compare="none")

    # The cards read the week before even with no compare, and so does the
    # goal: back to 80%, not up to the project's 70%.
    assert metric(result, "measure")["previous"] is None
    assert result["goal"] == pytest.approx(0.8)


@pytest.mark.parametrize("days", [1, 7, 14, 30, 90])
@pytest.mark.parametrize("with_analytics", [False, True])
def test_with_no_compare_the_filters_reach_the_period_the_goal_reads(
    observe_project, monkeypatch, days, with_analytics
):
    if with_analytics:
        monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    span = window(days)
    none = topic_detail.compare_window(observe_project, span, "none")
    goal = topic_detail.compare_window(
        observe_project, span, topic_detail.goal_compare(span)
    )

    earliest, latest = topic_detail.read_window(span, none)

    assert none["mode"] == "none"
    assert latest == span[1]
    assert earliest <= goal["start"]
    assert earliest <= span[1] - timedelta(days=14)


def test_with_no_compare_and_filters_on_the_goal_reads_the_month_before(
    observe_project, config, monkeypatch
):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)
    refunds = make_topic(observe_project, "Refund status")
    # This month the topic resolves 20 of 40 beside 60 other units (50
    # resolved), so the scope reads 70%; the 30 days before, 32 of 40.
    recent = add_facts(
        observe_project,
        refunds,
        40,
        outcome=lambda i: "resolved" if i < 20 else "unresolved",
    )
    before = add_facts(
        observe_project,
        refunds,
        40,
        days_ago=40,
        outcome=lambda i: "resolved" if i < 32 else "unresolved",
    )
    others = add_facts(
        observe_project,
        None,
        60,
        outcome=lambda i: "resolved" if i < 50 else "unresolved",
    )
    span = window(30)
    # The filters match every unit, read over the span the view reads them.
    earliest, latest = topic_detail.read_window(
        span, topic_detail.compare_window(observe_project, span, "none")
    )
    unit_ids = {
        fact.unit_id
        for fact in recent + before + others
        if earliest <= fact.started_at <= latest
    }

    result = topic_detail.detail(
        observe_project,
        refunds,
        window=span,
        compare="none",
        measure_id="resolution_rate",
        unit_ids=unit_ids,
    )

    # Back to the month before's 80%, not up to the scope's 70%.
    assert result["measure_average"] == pytest.approx(0.7)
    assert result["goal"] == pytest.approx(0.8)


@pytest.mark.parametrize(
    ("measure_id", "average"), [("ended_badly", 0.3), ("resolution_rate", 0.7)]
)
def test_no_rate_goal_on_the_falls_short_lens(
    observe_project, config, monkeypatch, measure_id, average
):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    seed_drop(observe_project, failed)

    result = read(observe_project, failed, measure_id=measure_id)

    # Its change cards set a goal on the units a day, not on the measure.
    assert result["goal"] is None
    assert result["measure_average"] == pytest.approx(average)


def test_without_a_drop_the_goal_is_the_project_average(
    observe_project, config, monkeypatch
):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)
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


def test_a_measure_that_is_not_a_rate_has_an_average_and_no_goal(
    observe_project, config, monkeypatch
):
    monkeypatch.setattr(topic_detail, "_optional", with_changes)
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 10, metrics={"cost_usd": 0.3})
    add_facts(observe_project, None, 10, metrics={"cost_usd": 0.1})

    result = read(observe_project, refunds, measure_id="cost_per_session")

    assert result["goal"] is None
    assert result["measure_average"] == pytest.approx(0.2)


def test_no_goal_without_the_changes_module(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    seed_drop(observe_project, refunds)

    result = read(observe_project, refunds)

    assert result["goal"] is None
    assert result["measure_average"] == pytest.approx(0.7)


def test_the_page_names_its_compare_window_and_series_span(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3)

    result = read(observe_project, refunds)
    off = read(observe_project, refunds, compare="none")

    assert result["compare"]["mode"] == "prev7"
    assert result["compare"]["label"] == "Previous 7 days"
    assert result["compare"]["start"] < result["compare"]["end"]
    assert result["compare"]["marker"] is None
    assert off["compare"]["mode"] == "none"
    assert off["compare"]["start"] is None
    # The series spans the same 14 days whatever the window.
    assert result["series_days"] == 14
    # No measures module: the page keeps its own outcome words.
    assert result["outcome_labels"] is None


def test_each_day_counts_the_units_that_ended_badly(
    observe_project, config, monkeypatch
):
    asked = []

    def daily(project, lens, topic_ids, *, window, measure_id, unit_ids):
        asked.append(measure_id)
        share = 0.25 if measure_id == "ended_badly" else 0.75
        return {
            str(topic_ids[0]): [
                {"date": "2026-11-30", "sessions": 8, "measure": share},
                {"date": "2026-12-01", "sessions": 0, "measure": None},
            ]
        }

    analytics = types.SimpleNamespace(
        topic_rows=lambda *args, **kwargs: [],
        daily=daily,
        compare_window=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        topic_detail,
        "_optional",
        lambda name: analytics if name == "analytics" else None,
    )
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 4)

    result = read(observe_project, refunds, measure_id="resolution_rate")

    # The page's own measure, then Ended badly for the count beside it.
    assert asked == ["resolution_rate", "ended_badly"]
    assert result["series"][0]["measure"] == pytest.approx(0.75)
    assert result["series"][0]["ended_badly"] == 2
    assert result["series"][1]["ended_badly"] is None

    # On Ended badly itself the same read gives the count.
    asked.clear()
    result = read(observe_project, refunds, measure_id="ended_badly")
    assert asked == ["ended_badly"]
    assert result["series"][0]["ended_badly"] == 2


def test_outcome_labels_come_in_the_project_words(observe_project, config, monkeypatch):
    asked = []
    words = {
        "resolved": "Completed",
        "partial": "Partly",
        "escalated": "Returned",
        "unresolved": "Failed",
        "unclear": "Unclear",
    }

    def outcome_words(project, unit):
        asked.append(unit)
        return words

    measures = types.SimpleNamespace(outcome_words=outcome_words)
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: measures if name == "measures" else None
    )
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3)

    result = read(observe_project, refunds)

    assert result["outcome_labels"] == words
    assert asked == ["sessions"]


# ─── Sub-topics and the other lens ───────────────────────────────────────────
def test_a_sub_topic_is_worse_at_ten_points_on_thirty_units(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    late = make_topic(observe_project, "Late refund", parent=refunds)
    done = make_topic(observe_project, "Refund done", parent=refunds)
    small = make_topic(observe_project, "Partial refund", parent=refunds)
    add_facts(
        observe_project,
        refunds,
        30,
        sub_topic=late,
        outcome=lambda i: "resolved" if i < 15 else "unresolved",
    )
    add_facts(observe_project, refunds, 30, sub_topic=done)
    add_facts(observe_project, refunds, 10, sub_topic=small, outcome="unresolved")

    subs = {s["name"]: s for s in read(observe_project, refunds)["subtopics"]}

    assert subs["Late refund"]["worse"] is True
    assert subs["Late refund"]["sessions"] == 30
    assert subs["Refund done"]["worse"] is False
    # Far worse, but on fewer than 30 units.
    assert subs["Partial refund"]["worse"] is False
    assert subs["Partial refund"]["outcomes"]["unresolved"] == 10
    # Biggest first.
    assert [s["name"] for s in read(observe_project, refunds)["subtopics"]][-1] == (
        "Partial refund"
    )


def test_a_sub_topic_is_worse_only_where_that_was_tested(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    late = make_topic(observe_project, "Late refund", parent=refunds)
    # 15 of 30 against 40 of 60 on the rest: 11 points under the topic, which
    # one split of thirty sessions in six gives by chance. Each costs twice.
    for sub, n, resolved, cost in ((late, 30, 15, 0.2), (None, 60, 40, 0.1)):
        add_facts(
            observe_project,
            refunds,
            n,
            sub_topic=sub,
            outcome=lambda i, k=resolved: "resolved" if i < k else "unresolved",
            metrics={"cost_usd": cost},
        )

    (sub,) = read(observe_project, refunds)["subtopics"]
    assert sub["measure"]["value"] == pytest.approx(0.5)
    assert sub["worse"] is False
    # Nothing tests a cost.
    page = read(observe_project, refunds, measure_id="cost_per_session")
    (sub,) = page["subtopics"]
    assert sub["measure"]["value"] == pytest.approx(0.2)
    assert sub["worse"] is False


@pytest.mark.parametrize("with_analytics", [False, True])
def test_a_sub_topics_own_page_counts_its_sessions(
    observe_project, config, monkeypatch, with_analytics
):
    """With the list's reads installed, as the app runs, and without them."""
    if with_analytics:
        monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    refunds = make_topic(observe_project, "Refund status")
    late = make_topic(observe_project, "Late refund", parent=refunds)
    add_facts(observe_project, refunds, 6, user_id="u-1")
    add_facts(
        observe_project,
        refunds,
        4,
        sub_topic=late,
        outcome="unresolved",
        user_id="u-2",
    )

    page = read(observe_project, late)

    assert page["topic"]["sessions"] == 4
    assert page["topic"]["share"] == pytest.approx(0.4)
    assert page["topic"]["users"] == 1
    assert page["topic"]["outcomes"]["unresolved"] == 4
    assert page["topic"]["parent_id"] == str(refunds.id)
    whole = read(observe_project, refunds)
    # The topic's own page still counts them with the rest of it.
    assert whole["topic"]["sessions"] == 10
    if with_analytics:
        # Each page's trend holds the units it counts, a day at a time.
        for shown, units, bad in ((page, 4, 4), (whole, 10, 4)):
            days = [day for day in shown["series"] if day["sessions"]]
            assert [(d["sessions"], d["ended_badly"]) for d in days] == [(units, bad)]


def test_cross_lens_is_high_at_twice_its_usual_share(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    tool_failed = make_topic(observe_project, "Tool failed", lens="short")
    slow = make_topic(observe_project, "Slow reply", lens="short")
    mine = add_facts(observe_project, refunds, 20)
    # Half of this topic hit Tool failed; one hit Slow reply.
    assign(observe_project, mine[:10], tool_failed)
    assign(observe_project, mine[10:11], slow)
    # The rest of the project: 80 units, 2 Tool failed, 50 Slow reply.
    rest = add_facts(observe_project, None, 80)
    assign(observe_project, rest[:2], tool_failed)
    assign(observe_project, rest[2:52], slow)

    cross = {c["name"]: c for c in read(observe_project, refunds)["cross_lens"]}

    assert cross["Tool failed"]["lens"] == "short"
    assert cross["Tool failed"]["sessions"] == 10
    assert cross["Tool failed"]["share"] == pytest.approx(0.5)
    assert cross["Tool failed"]["usual_share"] == pytest.approx(0.12)
    assert cross["Tool failed"]["high"] is True
    assert cross["Slow reply"]["high"] is False


def test_cross_lens_leaves_out_the_catch_all_other(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    other = make_topic(observe_project, "Other", lens="short")
    kinds = [
        make_topic(observe_project, f"Failure {index}", lens="short")
        for index in range(4)
    ]
    mine = add_facts(observe_project, refunds, 40)
    # Other is the biggest, but no kind of failure: four real ones show.
    assign(observe_project, mine[:20], other)
    for index, kind in enumerate(kinds):
        assign(observe_project, mine[20 + index * 2 : 22 + index * 2], kind)

    names = [c["name"] for c in read(observe_project, refunds)["cross_lens"]]

    assert "Other" not in names
    assert sorted(names) == [f"Failure {index}" for index in range(4)]


def test_signals_are_empty_when_every_fact_was_read_without_a_model(
    observe_project, config
):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 5, reading_mode="basic", signals={"reasked": 1})

    assert read(observe_project, refunds)["signals"] == {}


def test_signals_rate_against_the_project(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 10, signals={"reasked": 1})
    add_facts(observe_project, None, 30, signals={"reasked": 0})

    signals = read(observe_project, refunds)["signals"]

    assert signals["reasked"]["rate"] == pytest.approx(1.0)
    assert signals["reasked"]["project_rate"] == pytest.approx(0.25)
    assert set(signals) == {"reasked", "corrected", "left_mid", "asked_human"}


def test_a_silent_failure_needs_no_errors_and_users_showing_it(observe_project, config):
    quiet = make_topic(observe_project, "Refund status")
    add_facts(observe_project, quiet, 30, signals={"reasked": 1})
    add_facts(observe_project, None, 70, signals={"reasked": 0})
    erroring = make_topic(observe_project, "Billing")
    add_facts(
        observe_project,
        erroring,
        30,
        signals={"reasked": 1},
        metrics={"error_count": 1},
    )

    silent = read(observe_project, quiet)
    loud = read(observe_project, erroring)

    assert silent["topic"]["silent_failure"] is True
    assert silent["story"] == "silent"
    assert loud["topic"]["silent_failure"] is False


@pytest.mark.parametrize("with_analytics", [False, True])
def test_the_page_marks_a_silent_failure_as_the_topics_list_does(
    observe_project, config, monkeypatch, with_analytics
):
    """Promo code: users re-ask and the readings saw the agent fall short,
    but no error was logged. The list calls it a silent failure, so the page
    does too (it once counted any shortfall as an error), and it never says
    "Costs the most" from a read of this one topic. With the list's read
    installed, the page runs the list's own rule on the row's counts."""
    from tracer.services.topics import analytics

    asked = []
    if with_analytics:
        monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
        real = analytics.silent_signal

        def spy(group, base, **kwargs):
            asked.append((group.get("topic_id"), base.get("reasked")))
            return real(group, base, **kwargs)

        monkeypatch.setattr(analytics, "silent_signal", spy)
    promo = make_topic(observe_project, "Promo code not working")
    add_facts(
        observe_project,
        promo,
        40,
        signals={"reasked": 1},
        failure_present=True,
        metrics={"error_count": 0, "cost_usd": 0.05},
    )
    # The rest of the lens: read and sorted, in no topic (Other).
    add_facts(observe_project, None, 160, signals={"reasked": 0}, lens="want")

    result = read(observe_project, promo)

    assert result["topic"]["silent_failure"] is True
    assert result["topic"]["chips"][0] == "silent_failure"
    assert "costs_most" not in result["topic"]["chips"]
    assert result["story"] == "silent"
    # The error count agrees with the silent rule: none logged, though the
    # readings saw all 40 fall short (it read 40 beside the silent chip).
    assert result["errors"] == 0
    if with_analytics:
        # The page's call: the row's group against the page's project rate.
        assert any(
            tid == str(promo.id) and base == pytest.approx(0.2) for tid, base in asked
        ), asked
        rows = analytics.topic_rows(
            observe_project,
            "want",
            window=window(),
            compare="prev7",
            measure_id=topic_detail.default_measure("want"),
            unit_ids=None,
        )
        row = next(r for r in rows if r["id"] == str(promo.id))
        assert "silent_failure" in row["chips"]


@pytest.mark.parametrize("with_analytics", [False, True])
def test_asking_for_a_person_on_a_hand_off_topic_is_no_silent_failure(
    observe_project, config, monkeypatch, with_analytics
):
    if with_analytics:
        monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    human = make_topic(observe_project, "Talk to a human", expected_handoff=True)
    add_facts(
        observe_project,
        human,
        40,
        signals={"asked_human": 1},
        metrics={"error_count": 0},
    )
    add_facts(observe_project, None, 160, signals={"asked_human": 0}, lens="want")

    assert read(observe_project, human)["topic"]["silent_failure"] is False


@pytest.mark.parametrize("with_analytics", [False, True])
def test_without_the_rows_read_the_page_runs_the_shared_rule(
    observe_project, config, monkeypatch, with_analytics
):
    """With no row read to take the topic's counts from (no analytics, or
    its read gave nothing), the page runs ``measures.silent_on`` on its own
    counts: 20 of 40 re-asked against 20 of the 200 units in scope."""
    from tracer.services.topics import measures

    if with_analytics:
        monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
        monkeypatch.setattr(topic_detail, "_analytics_row", lambda ctx: None)
    asked = []
    real = measures.silent_on

    def spy(n, errored, rate, base):
        asked.append((n, errored, rate, base))
        return real(n, errored, rate, base)

    monkeypatch.setattr(measures, "silent_on", spy)
    promo = make_topic(observe_project, "Promo code")
    add_facts(observe_project, promo, 20, signals={"reasked": 1})
    add_facts(observe_project, promo, 20, signals={"reasked": 0})
    add_facts(observe_project, None, 160, signals={"reasked": 0}, lens="want")

    assert read(observe_project, promo)["topic"]["silent_failure"] is True
    assert any(
        n == 40
        and errored == 0
        and rate == pytest.approx(0.5)
        and base == pytest.approx(0.1)
        for n, errored, rate, base in asked
    ), asked


@pytest.mark.parametrize("with_analytics", [False, True])
def test_without_the_rows_read_a_rate_exactly_ten_points_over_counts(
    observe_project, config, monkeypatch, with_analytics
):
    """6 of 40 re-asked (15%) against 10 of the 200 units in scope (5%):
    exactly +10 points, which the shared rule counts on the page too."""
    if with_analytics:
        monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
        monkeypatch.setattr(topic_detail, "_analytics_row", lambda ctx: None)
    promo = make_topic(observe_project, "Promo code")
    add_facts(observe_project, promo, 6, signals={"reasked": 1})
    add_facts(observe_project, promo, 34, signals={"reasked": 0})
    add_facts(observe_project, None, 4, signals={"reasked": 1}, lens="want")
    add_facts(observe_project, None, 156, signals={"reasked": 0}, lens="want")

    assert read(observe_project, promo)["topic"]["silent_failure"] is True


# ─── Incidence ───────────────────────────────────────────────────────────────
PROMPT = {
    "key": "prompt_version",
    "type": "system",
    "value_type": "string",
    "label": "Prompt version",
}


def incidence(project, topic, prop=PROMPT):
    return topic_detail.concentration_card(
        project,
        topic,
        prop=prop,
        kind="incidence",
        window=window(),
        measure_id="ended_badly",
        unit_ids=None,
        filters=[],
    )


def seed_versions(project, topic, *, hit_new=30):
    """v2.4: 250 units, ``hit_new`` in the topic; v2.3: 250, 10 in it."""
    add_facts(project, topic, hit_new, attrs={"prompt_version": "v2.4"})
    add_facts(project, None, 250 - hit_new, attrs={"prompt_version": "v2.4"})
    add_facts(project, topic, 10, attrs={"prompt_version": "v2.3"})
    add_facts(project, None, 240, attrs={"prompt_version": "v2.3"})


def test_incidence_flags_a_value_that_hits_this_twice_as_often(observe_project, config):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    seed_versions(observe_project, failed)

    card = incidence(observe_project, failed)

    values = {v["label"]: v for v in card["values"]}
    assert card["kind"] == "incidence"
    assert values["v2.4"]["value"] == pytest.approx(0.12)
    assert values["v2.4"]["rest"] == pytest.approx(0.04)
    assert values["v2.4"]["worse"] is True
    assert values["v2.3"]["worse"] is False
    assert card["worst"]["label"] == "v2.4"
    assert card["answer"] == "v2.4 12% vs 4%"
    # DENOMINATOR GUARD: every unit in scope with the value, never the
    # topic's own units (which would make every share 100%).
    assert not all(v["value"] == pytest.approx(1.0) for v in card["values"])
    assert all(v["all"] >= v["sessions"] for v in card["values"])
    assert values["v2.4"]["all"] == 250


def test_a_key_picked_in_another_case_reads_the_stored_one(observe_project, config):
    """The picker's "Prompt_Version" (as a catalog search names it) reads
    the readings' ``prompt_version``, not "No values"."""
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    seed_versions(observe_project, failed)

    card = incidence(observe_project, failed, prop={**PROMPT, "key": "Prompt_Version"})

    assert card["property"]["key"] == "prompt_version"
    assert card["answer"] == "v2.4 12% vs 4%"


def test_a_picked_attribute_is_titled_by_its_name_not_its_key(observe_project, config):
    """The picker names some attributes by their key ("language", "Ide"):
    the card reads "Language", "IDE", as Split by names them."""
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(observe_project, failed, 3, attrs={"ide": "vscode", "language": "en"})

    for key, label, shown in (
        ("language", "language", "Language"),
        ("ide", "Ide", "IDE"),
        ("language", "Spoken language", "Spoken language"),
    ):
        prop = {"key": key, "type": "attribute", "value_type": "string"}
        card = incidence(observe_project, failed, prop={**prop, "label": label})
        assert card["property"]["label"] == shown


def test_a_user_id_card_says_it_differs_per_topic(observe_project, config):
    """One value per user: the card says to use Split by, never "No values"
    (topic.js "Differs per topic · use Split by")."""
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(observe_project, failed, 3, user_id="u1")

    prop = {"key": "user.id", "type": "attribute", "value_type": "string"}
    card = incidence(observe_project, failed, prop={**prop, "label": "user.id"})

    assert card["folded"] is True
    assert card["answer"] == "Differs per topic"
    assert card["values"] == []
    assert card["property"]["label"] == "User"


def test_incidence_needs_thirty_units(observe_project, config):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    seed_versions(observe_project, failed, hit_new=29)

    card = incidence(observe_project, failed)

    assert all(not v["worse"] for v in card["values"])
    assert card["worst"] is None
    assert card["answer"] == "No clear gap"


def test_other_is_never_called_out(observe_project, config):
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    # Ten named values, 3 units each, all in the topic.
    for n in range(10):
        add_facts(observe_project, failed, 3, attrs={"prompt_version": f"w{n}"})
    # 38 values with one unit each, all in the topic: they fold into Other
    # (48 values in all, under the 50 that fold the whole card).
    add_facts(observe_project, failed, 38, attrs=lambda i: {"prompt_version": f"f{i}"})
    # Units with no version, outside the topic.
    add_facts(observe_project, None, 200)

    card = incidence(observe_project, failed)

    other = next(v for v in card["values"] if v["is_other"])
    assert other["label"] == "Other"
    assert other["sessions"] == 38
    assert other["value"] >= 2 * other["rest"]
    assert other["worse"] is False
    unset = next(v for v in card["values"] if v["is_unset"])
    assert unset["label"] == "Not set"
    assert unset["worse"] is False
    assert (
        len([v for v in card["values"] if not v["is_other"] and not v["is_unset"]])
        == 10
    )


def test_numbers_split_into_quartile_buckets(observe_project, config):
    slow = make_topic(observe_project, "Slow reply", lens="short")
    add_facts(observe_project, slow, 40, attrs=lambda i: {"wait_s": i + 1})
    add_facts(observe_project, None, 60, attrs=lambda i: {"wait_s": i + 41})

    card = incidence(
        observe_project,
        slow,
        prop={
            "key": "wait_s",
            "type": "attribute",
            "value_type": "number",
            "label": "wait_s",
        },
    )

    buckets = card["values"]
    assert len(buckets) >= 3
    assert all(b["cut"] is not None for b in buckets)
    assert buckets[0]["cut"]["lo"] is None
    assert buckets[0]["label"].startswith("< ")
    assert buckets[-1]["cut"]["hi"] is None
    assert buckets[-1]["label"].startswith("≥ ")
    assert sum(b["all"] for b in buckets) == 100
    # Whole seconds: each range starts after the one before it ends.
    ends = [b["label"].split("–") for b in buckets[1:-1]]
    assert all(int(b[0]) == int(a[1]) + 1 for a, b in zip(ends, ends[1:], strict=False))
    assert buckets[-1]["label"] == f"≥ {int(ends[-1][1]) + 1}"


def test_many_values_draw_the_topics_own_top_ones(observe_project, config):
    """A picked attribute with 60 values in the project and 12 in the topic:
    the topic's own ten biggest are drawn, the rest are Other, and the note
    says so. None of them is left as an empty card."""
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    for n in range(12):
        attrs = {"country": f"c{n:02}"}
        add_facts(observe_project, failed, 14 - n, attrs=attrs)
    add_facts(observe_project, None, 60, attrs=lambda i: {"country": f"c{i:02}"})

    prop = {"key": "country", "type": "attribute", "value_type": "string"}
    card = incidence(observe_project, failed, prop={**prop, "label": "Country"})

    assert card["folded"] is False
    assert card["note"] == "Top 10 of 60 values · rest in Other"
    named = [v for v in card["values"] if not v["is_other"]]
    assert [v["label"] for v in named] == [f"c{n:02}" for n in range(10)]
    assert [v["sessions"] for v in named] == [14 - n for n in range(10)]
    other = card["values"][-1]
    assert (other["label"], other["sessions"], other["all"]) == ("Other", 7, 57)


@pytest.mark.parametrize("in_topic", [40, 8])
def test_an_attribute_of_nearly_unique_values_draws_no_bars(
    observe_project, config, in_topic
):
    """An order id has one session per value: each bar would read 100% of it,
    whether the topic holds more of them than the card draws or fewer. Only
    four of the 80 orders came back once more."""
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(
        observe_project, failed, in_topic, attrs=lambda i: {"order_id": f"o{i:02}"}
    )
    add_facts(
        observe_project,
        None,
        84 - in_topic,
        attrs=lambda i: {"order_id": f"o{i + in_topic - 4:02}"},
    )
    prop = {"key": "order_id", "type": "attribute", "value_type": "string"}

    card = incidence(observe_project, failed, prop={**prop, "label": "Order id"})

    assert card["values"] == []
    few = "fewer than 3 sessions each, too few to compare"
    assert card["note"] == f"This topic's top values have {few}"
    # Once ten sessions more came back on one order, some do group: bars.
    add_facts(observe_project, None, 10, attrs={"order_id": "o00"})
    card = incidence(observe_project, failed, prop={**prop, "label": "Order id"})
    assert card["values"][0]["label"] == "o00"
    top = "Top 10 of 80 values · rest in Other"
    assert card["note"] == (top if in_topic > 10 else None)


def test_a_big_value_among_single_ones_is_drawn(observe_project, config):
    """Of 331 customers in 364 sessions, one has 34, and 30 of those failed."""
    failed = make_topic(observe_project, "Said done but tool failed", lens="short")
    add_facts(observe_project, failed, 30, attrs={"customer": "acme"})
    add_facts(observe_project, None, 4, attrs={"customer": "acme"})
    add_facts(observe_project, failed, 12, attrs=lambda i: {"customer": f"c{i:03}"})
    add_facts(observe_project, None, 318, attrs=lambda i: {"customer": f"c{i + 12:03}"})
    prop = {"key": "customer", "type": "attribute", "value_type": "string"}

    card = incidence(observe_project, failed, prop={**prop, "label": "Customer"})

    acme = card["values"][0]
    assert (acme["label"], acme["sessions"], acme["all"]) == ("acme", 30, 34)
    assert acme["worse"] is True
    assert card["note"] == "Top 10 of 331 values · rest in Other"


def test_a_measure_card_draws_the_topics_own_top_values(
    observe_project, config, monkeypatch
):
    """Country has 14 values in this topic and others elsewhere: the card
    draws the ten this topic holds most, with their rates, and Other."""
    monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    refunds = make_topic(observe_project, "Refund status")
    billing = make_topic(observe_project, "Billing")
    for n in range(14):
        add_facts(observe_project, refunds, 20 - n, attrs={"country": f"r{n:02}"})
        add_facts(observe_project, billing, 40, attrs={"country": f"b{n:02}"})

    prop = {"key": "country", "type": "attribute", "value_type": "string"}
    card = topic_detail.concentration_card(
        observe_project,
        refunds,
        prop={**prop, "label": "Country"},
        kind="measure",
        window=window(),
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )

    assert card["folded"] is False
    assert card["note"] == "Top 10 of 14 values · rest in Other"
    named = [v for v in card["values"] if not v["is_other"]]
    assert [v["label"] for v in named] == [f"r{n:02}" for n in range(10)]
    assert all(v["value"] == 1.0 for v in named)
    assert card["values"][-1]["label"] == "Other"


def test_a_group_is_worse_only_beyond_what_chance_gives(
    observe_project, config, monkeypatch
):
    """English 10 of 70 against 6 of 22 for the rest: 13 points apart, which
    chance gives one time in five, stood in red. A cost is not tested."""
    monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    refunds = make_topic(observe_project, "Refund status")

    def held(language, n, resolved, cost):
        add_facts(
            observe_project,
            refunds,
            n,
            attrs={"language": language},
            outcome=lambda i: "resolved" if i < resolved else "unresolved",
            metrics={"cost_usd": cost},
        )

    def card(measure_id="resolution_rate"):
        found = topic_detail.concentration_card(
            observe_project,
            refunds,
            prop={"key": "language", "type": "attribute", "value_type": "string"},
            kind="measure",
            window=window(),
            measure_id=measure_id,
            unit_ids=None,
            filters=[],
        )
        return found, {v["label"]: v for v in found["values"]}

    held("English", 70, 10, 0.2)
    held("Russian", 22, 6, 0.1)
    found, values = card()
    assert (values["English"]["value"], values["English"]["rest"]) == pytest.approx(
        (10 / 70, 6 / 22), abs=1e-3
    )
    assert values["English"]["worse"] is False
    assert (found["worst"], found["answer"]) == (None, "No clear gap")
    found, values = card("cost_per_session")
    assert values["English"]["value"] == pytest.approx(0.2)
    assert (values["English"]["worse"], found["worst"]) == (False, None)
    # As wide a gap on more of them is one.
    held("Russian", 100, 40, 0.1)
    found, values = card()
    assert values["English"]["worse"] is True
    assert found["worst"]["label"] == "English"


def test_a_card_picked_for_its_gap_counts_the_attributes_looked_at():
    """Of forty attributes one or more shows a gap that would pass alone."""
    read = SimpleNamespace(by_read=dict.fromkeys(range(40)))
    picked = topic_detail._attributes_seen(SimpleNamespace(split_found=[read]))
    alone = topic_detail._attributes_seen(SimpleNamespace(split_found=[]))
    assert (picked, alone) == (40, 1)
    gap = [(10, 40, 40, 80)]
    assert stats.apart(gap, alone) == [True]
    assert stats.apart(gap, picked) == [False]
    assert stats.apart([(5, 100, 60, 100)], picked) == [True]


# ─── Auto-picked cards ───────────────────────────────────────────────────────
def fake_split(topic_id):
    calls = SimpleNamespace(split=[], suggest=[])

    def suggest(project, **kwargs):
        calls.suggest.append(kwargs)
        return [
            {
                "key": "model",
                "label": "Model",
                "type": "system",
                "value_type": "string",
            },
            {
                "key": "provider",
                "label": "Provider",
                "type": "system",
                "value_type": "string",
            },
            {
                "key": "prompt_version",
                "label": "Prompt version",
                "type": "system",
                "value_type": "string",
            },
        ]

    def split(project, **kwargs):
        calls.split.append(kwargs)
        return {
            "property": {
                "key": kwargs["prop"]["key"],
                "label": kwargs["prop"]["label"],
                "type": "system",
                "value_type": "string",
                "kind": "enum",
            },
            "note": None,
            "values": [
                {
                    "v": "v2.4",
                    "label": "v2.4",
                    "sessions": 40,
                    "is_other": False,
                    "is_unset": False,
                    "cut": None,
                },
                {
                    "v": "v2.3",
                    "label": "v2.3",
                    "sessions": 60,
                    "is_other": False,
                    "is_unset": False,
                    "cut": None,
                },
                {
                    "v": "__other__",
                    "label": "Other",
                    "sessions": 30,
                    "is_other": True,
                    "is_unset": False,
                    "cut": None,
                },
            ],
            "rows": [
                {
                    "topic_id": topic_id,
                    "cells": [
                        {
                            "v": "v2.4",
                            "sessions": 40,
                            "measured": 40,
                            "value": 0.61,
                            "worse": True,
                        },
                        {
                            "v": "v2.3",
                            "sessions": 60,
                            "measured": 60,
                            "value": 0.88,
                            "worse": False,
                        },
                        # Marked worse by the split, but Other is never called
                        # out; it still counts in the rest (by its sessions
                        # with a reading).
                        {
                            "v": "__other__",
                            "sessions": 30,
                            "measured": 30,
                            "value": 0.88,
                            "worse": True,
                        },
                    ],
                }
            ],
            "blocked": None,
        }

    module = types.SimpleNamespace(suggest=suggest, split=split)
    return module, calls


def test_with_no_suggestion_the_top_attribute_still_shows(
    observe_project, config, monkeypatch
):
    """Which groups never disappears for want of a clearly worse group: the
    first system attribute with two values or more is drawn anyway."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3, attrs={"prompt_version": "v2.4"})
    add_facts(observe_project, refunds, 3, attrs={"prompt_version": "v2.3"})
    module, calls = fake_split(str(refunds.id))
    module.suggest = lambda project, **kwargs: []
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: module if name == "split" else None
    )

    cards = read(observe_project, refunds)["concentration"]

    assert [c["property"]["key"] for c in cards] == ["prompt_version"]
    assert [c["prop"]["key"] for c in calls.split] == ["prompt_version"]


def test_a_lone_card_gets_the_next_attribute_beside_it(
    observe_project, config, monkeypatch
):
    """Which groups never leaves half its row empty (topic.js concentrated):
    with one card, the next system attribute with two values or more is
    drawn beside it, then the attributes the units hold most."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(
        observe_project,
        refunds,
        3,
        attrs={"prompt_version": "v2.4", "service_version": "agent-1"},
    )
    add_facts(
        observe_project,
        refunds,
        3,
        attrs={"prompt_version": "v2.3", "service_version": "agent-2"},
    )
    module, calls = fake_split(str(refunds.id))
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: module if name == "split" else None
    )

    cards = read(observe_project, refunds)["concentration"]

    assert [c["property"]["key"] for c in cards] == [
        "prompt_version",
        "service_version",
    ]
    assert [c["prop"]["key"] for c in calls.split] == [
        "prompt_version",
        "service_version",
    ]


def test_a_lone_card_takes_an_attribute_the_units_hold(
    observe_project, config, monkeypatch
):
    """Without another system attribute, the lone card gets the attribute
    the topic's units hold most that has a few values: never the user's,
    nor one with a value per unit."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3, attrs={"prompt_version": "v2.4"})
    add_facts(observe_project, refunds, 3, attrs={"prompt_version": "v2.3"})
    module, calls = fake_split(str(refunds.id))
    held = []

    def attribute_keys(project, **kwargs):
        held.append(kwargs)
        return [
            {"key": "user.id", "value_type": "string", "distinct": 6, "units": 6},
            {"key": "request_id", "value_type": "string", "distinct": 900},
            {"key": "language", "value_type": "string", "distinct": 4, "units": 6},
            {"key": "country", "value_type": "string", "distinct": 5, "units": 5},
        ]

    module.attribute_keys = attribute_keys
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: module if name == "split" else None
    )

    cards = read(observe_project, refunds)["concentration"]

    assert [c["property"]["key"] for c in cards] == ["prompt_version", "language"]
    assert held and held[0]["topic_id"] == str(refunds.id)
    assert [c["prop"]["key"] for c in calls.split] == ["prompt_version", "language"]


def test_a_falls_short_topic_falls_back_when_its_suggestions_give_no_card(
    observe_project, config, monkeypatch
):
    """Which groups on a falls-short topic: a suggested attribute with too
    many values to draw gives no card, so the first system attribute with
    two values or more is drawn instead, as on every other topic."""
    failed = make_topic(observe_project, "Hung up early", lens="short")
    add_facts(
        observe_project,
        failed,
        60,
        attrs=lambda i: {
            "caller_id": f"c{i}",
            "prompt_version": "v2.4" if i % 2 else "v2.3",
        },
    )
    module, _calls = fake_split(str(failed.id))
    module.suggest = lambda project, **kwargs: [
        {
            "key": "caller_id",
            "label": "Caller",
            "type": "attribute",
            "value_type": "string",
        }
    ]
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: module if name == "split" else None
    )

    cards = read(observe_project, failed)["concentration"]

    assert [c["property"]["key"] for c in cards] == ["prompt_version"]
    assert cards[0]["kind"] == "incidence"


def test_the_cards_read_the_topics_units_once_and_say_the_same(
    observe_project, config, monkeypatch
):
    """Which groups splits every suggested attribute over one read of the
    topic's units: the cards are the ones a read per card gives."""
    from django.core.cache import cache

    from tracer.services.topics import split

    refunds = make_topic(observe_project, "Refund status")
    add_facts(
        observe_project,
        refunds,
        40,
        outcome="unresolved",
        attrs={"prompt_version": "v2.4", "plan_tier": "free"},
    )
    add_facts(
        observe_project,
        refunds,
        60,
        attrs={"prompt_version": "v2.3", "plan_tier": "team"},
    )
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: split if name == "split" else None
    )
    reads = []
    real = split.read_batch

    def counted(*args, **kwargs):
        reads.append([prop["key"] for prop in kwargs["props"]])
        return real(*args, **kwargs)

    monkeypatch.setattr(split, "read_batch", counted)
    cache.clear()
    batched = read(observe_project, refunds)["concentration"]
    assert reads and len(reads) == 1
    assert batched and any(card["worst"] for card in batched)

    monkeypatch.setattr(topic_detail, "_card_batch", lambda ctx, props: None)
    cache.clear()
    assert read(observe_project, refunds)["concentration"] == batched


def test_auto_picks_skip_model_and_provider(observe_project, config, monkeypatch):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 5)
    module, calls = fake_split(str(refunds.id))
    monkeypatch.setattr(
        topic_detail, "_optional", lambda name: module if name == "split" else None
    )

    cards = read(observe_project, refunds)["concentration"]

    assert [c["property"]["key"] for c in cards] == ["prompt_version"]
    assert [c["prop"]["key"] for c in calls.split] == ["prompt_version"]
    card = cards[0]
    assert card["kind"] == "measure"
    assert card["answer"] == "v2.4 61% vs 88%"
    assert card["worst"]["label"] == "v2.4"
    # Other is drawn, never called out.
    other = next(v for v in card["values"] if v["is_other"])
    assert other["worse"] is False
    # The page's filters are already in unit_ids: the split gets none.
    assert calls.split[0]["filters"] == []
    assert calls.split[0]["topic_ids"] == [str(refunds.id)]


# ─── Story ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("detail", "story"),
    [
        ({"topic": {"silent_failure": True}, "lens": {"id": "want"}}, "silent"),
        ({"topic": {"chips": ["silent_failure"]}, "lens": {"id": "want"}}, "silent"),
        (
            {
                "topic": {"chips": []},
                "lens": {"id": "want"},
                "metrics": [{"id": "sessions", "delta": 0.05}],
                "concentration": [{"values": [{"worse": True}]}],
            },
            "concentrated",
        ),
        (
            {
                "topic": {"chips": ["grew"]},
                "lens": {"id": "short"},
                "metrics": [{"id": "sessions", "delta": 0.05}],
                "concentration": [{"values": [{"worse": True}]}],
            },
            "falls_short",
        ),
        (
            {
                "topic": {"chips": ["grew"]},
                "lens": {"id": "want"},
                "metrics": [{"id": "sessions", "delta": 0.4}],
                "concentration": [{"values": [{"worse": True}]}],
            },
            "default",
        ),
        (
            # Up with all sessions, which is not growth.
            {
                "topic": {"chips": []},
                "lens": {"id": "want"},
                "metrics": [{"id": "sessions", "delta": 0.4}],
                "concentration": [{"values": [{"worse": True}]}],
            },
            "concentrated",
        ),
        ({"topic": {}, "lens": {"id": "want"}}, "default"),
    ],
)
def test_story_of(detail, story):
    assert topic_detail.story_of(detail) == story


# ─── Merged, missing modules, unit words ─────────────────────────────────────
def test_a_merged_topic_names_its_target_and_nothing_else(observe_project, config):
    target = make_topic(observe_project, "Refund status")
    merged = make_topic(
        observe_project,
        "Where is my refund",
        status=TopicStatus.MERGED,
        merged_into=target,
    )
    add_facts(observe_project, target, 5)

    result = read(observe_project, merged)

    assert result["topic"]["merged_into"] == {
        "id": str(target.id),
        "name": "Refund status",
    }
    assert result["topic"]["sessions"] == 0
    for key in (
        "metrics",
        "series",
        "markers",
        "subtopics",
        "cross_lens",
        "concentration",
    ):
        assert result[key] == []
    assert result["signals"] == {}
    assert result["alert"] is None
    assert result["goal"] is None
    assert result["measure_average"] is None
    assert result["story"] == "default"


def test_the_alert_says_whether_it_is_on_muted_or_off(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3)
    monitor = alerts.save_alert(
        observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        user=None,
        topic=refunds,
        lens="want",
        kind="measure_below",
        measure="resolution_rate",
        threshold=0.85,
        emails=["owner@example.com"],
    )

    alert = read(observe_project, refunds)["alert"]
    assert alert["id"] == str(monitor.id)
    assert alert["kind"] == "measure_below"
    assert alert["measure"] == "resolution_rate"
    assert alert["threshold"] == pytest.approx(0.85)
    assert alert["status"] == "on"

    UserAlertMonitor.no_workspace_objects.filter(id=monitor.id).update(is_mute=True)
    assert read(observe_project, refunds)["alert"]["status"] == "muted"

    # A hidden topic's alert is off whatever its mute says.
    refunds.status = TopicStatus.HIDDEN
    refunds.save(update_fields=["status"])
    assert read(observe_project, refunds)["alert"]["status"] == "disabled"


def test_the_measure_line_leads_when_the_default_alert_saves_two(
    observe_project, config
):
    """The default alert saves a drop below N% and a growth in a day, both
    under the page's measure; the drop leads whichever was saved last, so
    the chart can draw its "Alert below N%" line."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3)

    def save(kind, threshold):
        return alerts.save_alert(
            observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            user=None,
            topic=refunds,
            lens="want",
            kind=kind,
            measure="resolution_rate",
            threshold=threshold,
            emails=["owner@example.com"],
        )

    below = save("measure_below", 0.5)
    save("volume_jump", 0.5)

    alert = read(observe_project, refunds)["alert"]
    assert alert["id"] == str(below.id)
    assert alert["kind"] == "measure_below"
    assert alert["threshold"] == pytest.approx(0.5)


def test_the_page_measures_alert_leads_when_two_measures_have_one(
    observe_project, config
):
    """A topic may hold the same condition on two measures; the page reads
    the one on its own measure, whichever was saved last."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 3)

    def save(measure, threshold):
        return alerts.save_alert(
            observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            user=None,
            topic=refunds,
            lens="want",
            kind="measure_below",
            measure=measure,
            threshold=threshold,
            emails=["owner@example.com"],
        )

    resolution = save("resolution_rate", 0.8)
    satisfied = save("satisfied_share", 0.6)

    alert = read(observe_project, refunds)["alert"]
    assert alert["id"] == str(resolution.id)
    assert alert["measure"] == "resolution_rate"
    other = read(observe_project, refunds, measure_id="satisfied_share")["alert"]
    assert other["id"] == str(satisfied.id)

    # A row saved before the measure was stored reads as the default one.
    resolution.filters = {k: v for k, v in resolution.filters.items() if k != "measure"}
    resolution.save()
    legacy = read(observe_project, refunds)["alert"]
    assert legacy["id"] == str(resolution.id)
    assert legacy["measure"] == "resolution_rate"


def test_the_chart_draws_the_changes_marked_as_expected(observe_project, config):
    """A change marked as expected is a break on every chart of the
    project: the topic page lists it with its explainer name, beside the
    releases, while it falls inside the chart's days."""
    from tracer.models.why import EXPECTED, SOURCE_UI, ChangeMarker

    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 6)

    def mark(days_ago, key):
        return ChangeMarker.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            kind=EXPECTED,
            name=f"Expected change {key}",
            at=timezone.now() - timedelta(days=days_ago),
            source=SOURCE_UI,
            metadata={"event_key": key, "display_name": "Tone v4"},
        )

    shown = mark(2, "k1")
    # Older than the chart's days: not drawn.
    mark(40, "k2")

    markers = read(observe_project, refunds)["markers"]
    assert markers == [
        {
            "id": str(shown.id),
            "name": "Tone v4",
            "at": topic_detail._iso(shown.at),
            "kind": EXPECTED,
            "attributed": False,
            "rule": None,
        }
    ]


def test_a_mark_made_on_an_explanation_is_drawn_on_its_own_number(
    observe_project, config
):
    """The design: marking Tone v4 as expected puts its break on every Tone
    chart, not on Resolution rate's. A mark made on an explanation is drawn
    on charts of the number it explained; one with none behind it on all."""
    from tracer.models.why import (
        COMPLETED,
        EXPECTED,
        SOURCE_UI,
        ChangeMarker,
        WhyExplanation,
    )

    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 6)

    def explained(metric):
        return WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            status=COMPLETED,
            request={"metric": metric},
            result={},
        )

    def mark(hours_ago, key, explanation=None):
        metadata = {"event_key": key, "display_name": key}
        if explanation is not None:
            metadata["explanation_id"] = str(explanation.id)
        return ChangeMarker.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            kind=EXPECTED,
            name=f"Expected change {key}",
            at=timezone.now() - timedelta(days=2, hours=hours_ago),
            source=SOURCE_UI,
            metadata=metadata,
        )

    eval_id = "906e2edd-a45c-540d-88ba-96b8012f5ff8"
    mark(3, "Tone v4", explained({"type": "eval_metric", "id": eval_id}))
    resolution = mark(
        2,
        "Resolution step",
        explained({"type": "topic_measure", "id": "resolution_rate"}),
    )
    by_hand = mark(1, "By hand")

    names = [
        (item["id"], item["name"])
        for item in read(observe_project, refunds)["markers"]
        if item["kind"] == EXPECTED
    ]
    assert names == [
        (str(resolution.id), "Resolution step"),
        (str(by_hand.id), "By hand"),
    ]
    upper = {"metric": {"type": "eval_metric", "id": eval_id.upper()}}
    assert topic_detail._explained_measure(upper) == f"eval:{eval_id}"
    assert topic_detail._explained_measure({"metric": {"type": "cost"}}) is None


def test_a_topic_just_tracked_reads_as_sorting_with_where_it_came_from(
    observe_project, config
):
    # Tracked from Ask a moment ago: its sort has started but counted
    # nothing yet, and no unit is in it.
    tracked = make_topic(
        observe_project,
        "No: Did the assistant resolve the customer's issue",
        lens="short",
        status=TopicStatus.CANDIDATE,
        origin="ask",
        sort_progress={
            "done": 0,
            "total": 0,
            "started_at": timezone.now().isoformat(),
            "finished_at": None,
        },
    )

    topic = read(observe_project, tracked)["topic"]

    assert topic["sessions"] == 0
    assert topic["sorting"] == {"done": 0, "total": 0, "pct": 0.0}
    assert topic["chips"][:2] == ["sorting", "from_ask"]


def test_a_topic_being_split_keeps_its_own_and_its_parts_units(observe_project, config):
    # Its units sort into the parts at once; until they finish, the page
    # reads them all, as the Topics list keeps its count.
    parts = [
        make_topic(observe_project, name) for name in ("Unexpected bill", "Co-pay")
    ]
    progress = {
        "done": 0,
        "total": 100,
        "started_at": timezone.now().isoformat(),
        "finished_at": None,
    }
    source = make_topic(
        observe_project,
        "Billing question",
        sort_progress=progress,
        origin_ref={"split_into": [str(part.id) for part in parts]},
    )
    add_facts(observe_project, source, 10)
    add_facts(observe_project, parts[0], 20)
    add_facts(observe_project, parts[1], 15, outcome="unresolved")

    topic = read(observe_project, source)["topic"]

    assert topic["sessions"] == 45
    assert topic["outcomes"]["unresolved"] == 15
    assert topic["sorting"] == {"done": 0, "total": 100, "pct": 0.0}
    assert topic["origin_ref"]["split_into"] == [str(part.id) for part in parts]
    # A part reads only its own.
    assert read(observe_project, parts[0])["topic"]["sessions"] == 20
    # The page's units read (the list, Build dataset and Ask picks) agrees
    # with the strip: the source's own and its parts' units.
    units = topic_detail.topic_units(
        observe_project, source, window=window(), unit_ids=None
    )
    assert len(units["unit_ids"]) == 45
    assert units["truncated"] is False
    part_units = topic_detail.topic_units(
        observe_project, parts[0], window=window(), unit_ids=None
    )
    assert len(part_units["unit_ids"]) == 20


def test_a_finished_sort_reads_as_settled(observe_project, config):
    settled = make_topic(
        observe_project,
        "Refund status",
        origin="ask",
        sort_progress={
            "done": 40,
            "total": 40,
            "started_at": timezone.now().isoformat(),
            "finished_at": timezone.now().isoformat(),
        },
    )
    add_facts(observe_project, settled, 3)

    topic = read(observe_project, settled)["topic"]

    assert topic["sorting"] is None
    assert "sorting" not in topic["chips"]
    assert "unsorted" not in topic["chips"]


def test_an_added_topic_nothing_could_seed_says_it_could_not_sort(
    observe_project, config
):
    # Added by hand, its sort finished with nothing to seed it from: it
    # holds no session, and the page offers to remove it.
    added = make_topic(
        observe_project,
        "Price match request",
        status=TopicStatus.CANDIDATE,
        origin="user",
        sort_progress={
            "done": 0,
            "total": 0,
            "started_at": timezone.now().isoformat(),
            "finished_at": timezone.now().isoformat(),
            "error": "no_seed",
        },
    )

    topic = read(observe_project, added)["topic"]

    assert topic["sessions"] == 0
    assert topic["sorting"] is None
    assert topic["chips"][0] == "unsorted"
    assert topic["chips"].count("unsorted") == 1


def test_a_found_topic_never_reads_as_unsorted(observe_project, config):
    found = make_topic(
        observe_project,
        "Refund status",
        origin="discovered",
        sort_progress={
            "started_at": timezone.now().isoformat(),
            "finished_at": timezone.now().isoformat(),
            "error": "no_seed",
        },
    )

    topic = read(observe_project, found)["topic"]

    assert "unsorted" not in topic["chips"]


def test_a_topic_its_sort_could_not_seed_reads_as_unsorted(observe_project, config):
    # Added by a person on a deployment that can't compare its words with
    # the sessions: the sort finished with none, so the page says so.
    added = make_topic(
        observe_project,
        "Flaky test retry",
        origin="user",
        sort_progress={
            "done": 0,
            "total": 0,
            "started_at": timezone.now().isoformat(),
            "finished_at": timezone.now().isoformat(),
            "error": "no_seed",
        },
    )

    topic = read(observe_project, added)["topic"]

    assert topic["sessions"] == 0
    assert topic["sorting"] is None
    assert topic["chips"][0] == "unsorted"


def test_the_page_opens_without_the_optional_modules(
    observe_project, config, monkeypatch
):
    # The real _optional, with each optional module missing.
    monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    for name in OPTIONAL:
        monkeypatch.setitem(sys.modules, f"tracer.services.topics.{name}", None)
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 6, attrs={"prompt_version": "v2.4"})

    result = read(observe_project, refunds)

    assert result["concentration"] == []
    assert result["markers"] == []
    assert result["series"] == []
    assert result["topic"]["id"] == str(refunds.id)
    assert result["topic"]["sessions"] == 6
    assert result["topic"]["why"] is None
    assert result["topic"]["chips"] == []
    assert [m["id"] for m in result["metrics"]][0] == "sessions"
    # No changes module: an average to read against, but no goal.
    assert result["goal"] is None
    assert result["measure_average"] == pytest.approx(1.0)


def test_a_failing_module_empties_only_its_section(
    observe_project, config, monkeypatch
):
    def broken(project, *args, **kwargs):
        raise RuntimeError("down")

    analytics = types.SimpleNamespace(
        topic_rows=broken, daily=broken, compare_window=broken
    )
    monkeypatch.setattr(
        topic_detail,
        "_optional",
        lambda name: analytics if name == "analytics" else None,
    )
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 4)

    result = read(observe_project, refunds)

    assert result["series"] == []
    assert result["topic"]["sessions"] == 4
    assert metric(result, "sessions")["value"] == 4


# ─── The head read ───────────────────────────────────────────────────────────
def head(project, topic, **kwargs):
    return topic_detail.detail(
        project,
        topic,
        window=window(),
        compare=kwargs.pop("compare", "prev7"),
        measure_id=topic_detail.default_measure(topic.lens),
        unit_ids=None,
        part=topic_detail.PART_HEAD,
    )


def test_the_head_reads_the_strip_as_the_whole_page_does(observe_project, config):
    """The header and the strip read first: the same row, cells, signals
    and route as the whole page, the sections below left empty."""
    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 40, days_ago=9, outcome="resolved")
    add_facts(
        observe_project,
        refunds,
        30,
        outcome="unresolved",
        signals={"reasked": 1},
        attrs={"prompt_version": "v2.4"},
    )
    add_facts(observe_project, refunds, 20, attrs={"prompt_version": "v2.3"})
    add_facts(observe_project, None, 60, lens="want")

    whole = read(observe_project, refunds)
    first = head(observe_project, refunds)

    assert first["partial"] is True
    assert "partial" not in whole
    assert first["topic"] == whole["topic"]
    assert first["metrics"] == whole["metrics"]
    assert first["signals"] == whole["signals"]
    assert first["errors"] == whole["errors"]
    assert first["route"] == whole["route"]
    assert first["compare"]["mode"] == whole["compare"]["mode"] == "prev7"
    for section in ("series", "subtopics", "cross_lens", "concentration", "markers"):
        assert first[section] == [], section
    assert first["goal"] is None and first["count_goal"] is None


def test_a_head_asked_for_once_the_page_is_kept_is_the_page(
    observe_project, config, monkeypatch
):
    from django.core.cache import cache

    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 6)
    monkeypatch.setattr(topic_detail, "_detail_key", lambda ctx: "topics-detail:t")
    cache.clear()
    whole = read(observe_project, refunds)

    def never(ctx):
        raise AssertionError("the kept page answers the head")

    monkeypatch.setattr(topic_detail, "_detail_head", never)
    again = head(observe_project, refunds)

    assert "partial" not in again
    assert again["metrics"] == whole["metrics"]
    cache.clear()


def test_the_head_is_kept_apart_from_the_page(observe_project, config, monkeypatch):
    """A head is kept under its own key: a second head reads nothing again,
    and the whole page after it is still read in full."""
    from django.core.cache import cache

    refunds = make_topic(observe_project, "Refund status")
    add_facts(observe_project, refunds, 6)
    monkeypatch.setattr(topic_detail, "_detail_key", lambda ctx: "topics-detail:t")
    cache.clear()
    heads = []
    bodies = []
    real_head, real_body = topic_detail._detail_head, topic_detail._detail_body
    monkeypatch.setattr(
        topic_detail, "_detail_head", lambda ctx: heads.append(1) or real_head(ctx)
    )
    monkeypatch.setattr(
        topic_detail, "_detail_body", lambda ctx: bodies.append(1) or real_body(ctx)
    )

    head(observe_project, refunds)
    second = head(observe_project, refunds)
    whole = read(observe_project, refunds)

    assert heads == [1]
    assert second["partial"] is True
    assert bodies == [1]
    assert "partial" not in whole
    cache.clear()


def test_topics_of_one_window_share_the_scope_summary(
    observe_project, config, monkeypatch
):
    """The project's every unit over the window is summed once per data
    stamp: another topic's page of the same window reads it from the copy,
    and the numbers are the ones a fresh read gives."""
    from django.core.cache import cache

    refunds = make_topic(observe_project, "Refund status")
    orders = make_topic(observe_project, "Track an order")
    add_facts(observe_project, refunds, 12, outcome="unresolved")
    add_facts(observe_project, orders, 30)
    monkeypatch.setattr(
        topic_detail._Context, "stamp", property(lambda self: "stamp-1")
    )
    scans = []
    real = topic_detail._summary

    def counted(qs, measure_ids, *, scope=False):
        if scope:
            scans.append(1)
        return real(qs, measure_ids, scope=scope)

    monkeypatch.setattr(topic_detail, "_summary", counted)
    cache.clear()
    span = window()

    def page_of(topic):
        return topic_detail.detail(
            observe_project,
            topic,
            window=span,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
        )

    first = page_of(refunds)
    second = page_of(orders)

    assert scans == [1]
    assert metric(first, "sessions")["value"] == 12
    assert metric(second, "sessions")["value"] == 30
    assert first["measure_average"] == second["measure_average"]
    cache.clear()


@pytest.mark.parametrize(
    ("source", "unit", "words"),
    [
        ("simulator", "traces", {"one": "call", "many": "calls"}),
        ("observe", "traces", {"one": "run", "many": "runs"}),
        ("observe", "sessions", {"one": "session", "many": "sessions"}),
    ],
)
def test_unit_label(source, unit, words):
    assert topic_detail.unit_label(SimpleNamespace(source=source), unit) == words


@pytest.mark.parametrize("key", ["fi", "fi.skill", "fi.skill.files_read.path"])
def test_a_skill_file_read_attribute_is_no_measure(observe_project, key):
    assert topic_detail.known_measure(observe_project, "want", f"attr:{key}") is False
    assert topic_detail.known_measure(observe_project, "want", "attr:plan") is True


# ─── A filtered page's own units ─────────────────────────────────────────────
def _filtered_page(project, monkeypatch, name="Refund status"):
    """A page of ``name`` read under a filter keeping some of its units and
    some of another topic's, with every module: ``(page, the topic, the
    filter's units, its own of them)``. ``page(pick)`` reads it with its own
    units picked out first, or not."""
    from django.core.cache import cache

    from tracer.services.topics import scope

    monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    refunds = make_topic(project, name)
    others = make_topic(project, "Delivery")
    failed = make_topic(project, "Tool failed", lens="short")
    plans = {"prompt_version": "v2.4", "plan": "free"}
    mine = add_facts(project, refunds, 36, attrs=plans)
    mine += add_facts(
        project,
        refunds,
        34,
        outcome="unresolved",
        attrs={"prompt_version": "v2.3", "plan": "team"},
    )
    mine += add_facts(project, refunds, 40, days_ago=9, attrs=plans)
    rest = add_facts(project, others, 45, attrs=plans)
    assign(project, mine[:20], failed)
    assign(project, rest[:5], failed)
    own = {fact.unit_id for fact in mine[3:]}
    ids = own | {fact.unit_id for fact in rest[4:]}
    span = window()

    def page(pick: bool) -> dict:
        cache.clear()
        monkeypatch.setattr(topic_detail, "OWN_IDS_MIN", 0 if pick else 10**9)
        return topic_detail.detail(
            project,
            refunds,
            window=span,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=scope.UnitIds(ids),
        )

    return page, refunds, ids, own


# Each of the page's reads of the topic looked for the filter's units of every
# topic among every unit of the lens.
def test_a_filtered_page_reads_its_own_units_and_says_the_same(
    observe_project, config, monkeypatch
):
    from tracer.services.topics import store

    page, refunds, ids, own = _filtered_page(observe_project, monkeypatch)
    whole = page(pick=False)
    assert whole["topic"]["sessions"] == 67
    assert whole["cross_lens"][0]["sessions"] == 17
    assert whole["concentration"]

    asked = []
    real = store.assignments

    def assignments(*args, **kwargs):
        if kwargs.get("topic_ids") and kwargs.get("unit_ids") is not None:
            asked.append(set(kwargs["unit_ids"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "assignments", assignments)
    assert page(pick=True) == whole
    # Picked once from the filter's units, then every read is of them.
    assert asked[0] == ids
    assert len(asked) > 5 and all(kept == own for kept in asked[1:])


# The row of a filtered page set no week before against its units: its
# measure had no change, and Got worse, Grew and Fewer never showed.
@pytest.mark.parametrize("pick", [True, False])
def test_a_filtered_pages_row_is_set_against_the_week_before(
    observe_project, config, monkeypatch, pick
):
    page, _, _, _ = _filtered_page(observe_project, monkeypatch)
    found = page(pick=pick)
    row = found["topic"]
    # The filter keeps 33 completed of the week's 67, and all 40 of the week
    # before's, every one completed.
    assert row["measure"]["value"] == pytest.approx(33 / 67, abs=1e-3)
    assert row["measure"]["previous"] == pytest.approx(1.0)
    assert row["measure"]["delta"] == pytest.approx(33 / 67 - 1, abs=1e-3)
    assert row["measure"]["significant"] is True
    assert "got_worse" in row["chips"]
    # The number strip, read from the same units, says the same change.
    strip = {cell["id"]: cell for cell in found["metrics"]}
    assert strip["measure"]["previous"] == pytest.approx(
        row["measure"]["previous"], abs=1e-3
    )
    assert strip["sessions"]["previous"] == 40


@pytest.mark.parametrize("measure", ["resolution_rate", "cost_per_session"])
def test_a_filtered_page_counts_the_week_before_in_the_pass_over_the_week(
    observe_project, config, monkeypatch, measure
):
    """What the topic's growth is set against: the filter's units of the week
    before were a pass of their own, as long as the one over the week's."""
    from tracer.services.topics import analytics, scope

    page, refunds, ids, _ = _filtered_page(observe_project, monkeypatch)
    ctx = topic_detail._Context(
        observe_project,
        refunds,
        window=window(),
        compare="prev7",
        measure_id=measure,
        unit_ids=scope.UnitIds(ids),
    )
    by_itself = topic_detail._summary(ctx.scope_now, [measure], scope=True)
    before = analytics.unit_counts(observe_project, ctx.unit, ctx.prev_window, ids)

    with CaptureQueriesContext(connection) as asked:
        found = ctx._filtered_scope()

    assert len(asked) == 1
    assert found == {**by_itself, "before": before["_units"]}
    assert (found["n"], found["before"]) == (67 + 41, 40)

    # The page says what it did with a pass for each, and makes no second one.
    whole = page(pick=True)
    with monkeypatch.context() as apart:
        apart.setattr(topic_detail._Context, "_filtered_scope", lambda self: None)
        assert page(pick=True) == whole
    monkeypatch.setattr(analytics, "_prior_counts", None)
    assert page(pick=True) == whole


def test_a_compare_that_reaches_into_the_window_is_counted_by_itself(
    observe_project, config, monkeypatch
):
    """The days before a release can be days of the window too: a unit of
    both is in both counts."""
    from tracer.services.topics import analytics, scope

    _, refunds, ids, _ = _filtered_page(observe_project, monkeypatch)
    ctx = topic_detail._Context(
        observe_project,
        refunds,
        window=window(),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=scope.UnitIds(ids),
    )
    start, end = ctx.window
    ctx.prev_window = (start - timedelta(days=3), end)
    assert ctx._filtered_scope() is None
    assert "before" not in ctx.summary_scope
    both = analytics.unit_counts(observe_project, ctx.unit, ctx.prev_window, ids)
    assert ctx.n_scope == 108 and ctx.n_before == both["_units"] == 148


def test_the_lens_own_other_topic_keeps_the_filters_units(
    observe_project, config, monkeypatch
):
    # Its page also counts the units of hidden topics and unsorted ones.
    page, other, ids, _ = _filtered_page(observe_project, monkeypatch, "Other")
    hidden = make_topic(observe_project, "Hidden", status=TopicStatus.HIDDEN)
    extra = add_facts(observe_project, hidden, 5)
    ids |= {fact.unit_id for fact in extra}
    whole = page(pick=False)
    assert whole["topic"]["sessions"] == 72
    assert page(pick=True) == whole


@pytest.mark.parametrize("filtered", [False, True])
def test_a_change_is_as_real_on_its_page_as_in_the_list(
    observe_project, config, monkeypatch, filtered
):
    """The list tests its topics' changes together. A fall that alone would
    pass (Fisher p 0.09) is there one of many that chance gives, so the
    topic's own page does not call it real either."""
    from tracer.services.topics import analytics

    monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    code = make_topic(observe_project, "Code Writing")
    kept = []

    def week(topic, resolved, n, days_ago):
        facts = add_facts(
            observe_project,
            topic,
            n,
            days_ago=days_ago,
            outcome=lambda i: "resolved" if i < resolved else "unresolved",
        )
        kept.extend(fact.unit_id for fact in facts)

    week(code, 21, 79, 9)
    week(code, 14, 90, 1)

    def page():
        return read(observe_project, code, unit_ids=set(kept) if filtered else None)

    def listed():
        rows = analytics.topic_rows(
            observe_project,
            "want",
            window=window(),
            compare="prev7",
            measure_id=topic_detail.default_measure("want"),
            unit_ids=set(kept) if filtered else None,
            prev_unit_ids=set(kept) if filtered else None,
        )
        return next(row["measure"] for row in rows if row["id"] == str(code.id))

    # The only topic: judged alone, in the list too.
    alone = page()
    assert metric(alone, "measure")["significant"] is True
    assert alone["topic"]["measure"]["significant"] is listed()["significant"] is True

    # With nine more that held, it is one of ten.
    for i in range(9):
        steady = make_topic(observe_project, f"Topic {i}")
        week(steady, 5, 10, 9)
        week(steady, 5, 10, 1)
    among = page()
    row = among["topic"]["measure"]
    assert row["delta"] == pytest.approx(14 / 90 - 21 / 79, abs=1e-3)
    assert row["q"] == pytest.approx(listed()["q"], abs=1e-3)
    assert row["q"] > 0.5
    assert row["significant"] is listed()["significant"] is False
    assert metric(among, "measure")["significant"] is False
    assert "got_worse" not in among["topic"]["chips"]


def test_the_list_a_change_is_judged_by_is_read_beside_the_topics_series(
    observe_project, config, monkeypatch
):
    """Begun once the topic's row was read, it made a filtered page of a topic
    that changed wait for it alone. It is read for no topic that held."""
    from tracer.services.topics import analytics

    code = make_topic(observe_project, "Code Writing")
    steady = make_topic(observe_project, "Steady")
    for topic, before, after in ((code, 60, 20), (steady, 40, 40)):
        for resolved, days_ago in ((before, 9), (after, 1)):
            add_facts(
                observe_project,
                topic,
                80,
                days_ago=days_ago,
                outcome=lambda i, n=resolved: "resolved" if i < n else "unresolved",
            )
    ahead, inside = [], []
    prefetch, listed_q = analytics.prefetch, analytics.listed_q

    def at_once(calls, **kwargs):
        inside.append(1)
        try:
            return prefetch(calls, **kwargs)
        finally:
            inside.pop()

    def judged(*args, **kwargs):
        ahead.append(bool(inside))
        return listed_q(*args, **kwargs)

    monkeypatch.setattr(analytics, "prefetch", at_once)
    monkeypatch.setattr(analytics, "listed_q", judged)

    def row(topic) -> dict:
        ahead.clear()
        [found] = analytics.topic_rows(
            observe_project,
            "want",
            window=window(),
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            topic_ids=[str(topic.id)],
            _context={"stamp": f"judged-{topic.id}"},
        )
        return found["measure"]

    assert row(code)["significant"] is True
    # Then once more, from the copies that left.
    assert ahead == [True, False]
    assert row(steady)["significant"] is False
    assert ahead == []


@pytest.mark.parametrize("filtered", [False, True])
def test_a_sub_topics_change_is_judged_with_the_topics_others(
    observe_project, config, monkeypatch, filtered
):
    """As a topic's among the topics: a fall that passes by itself is one of
    ten sub-topics' changes, nine of which held."""
    from django.core.cache import cache

    monkeypatch.setattr(topic_detail, "_optional", REAL_OPTIONAL)
    writing = make_topic(observe_project, "Writing")
    essays = make_topic(observe_project, "Essays", parent=writing)
    kept = []

    def week(sub, resolved, n, days_ago):
        facts = add_facts(
            observe_project,
            writing,
            n,
            days_ago=days_ago,
            sub_topic=sub,
            outcome=lambda i: "resolved" if i < resolved else "unresolved",
        )
        kept.extend(fact.unit_id for fact in facts)

    def page():
        cache.clear()
        return read(observe_project, essays, unit_ids=set(kept) if filtered else None)

    week(essays, 21, 79, 9)
    week(essays, 14, 90, 1)
    # Another topic's many are none of its others.
    for i in range(3):
        add_facts(observe_project, make_topic(observe_project, f"Topic {i}"), 5)
    assert metric(page(), "measure")["significant"] is True

    for i in range(9):
        steady = make_topic(observe_project, f"Letters {i}", parent=writing)
        week(steady, 5, 10, 9)
        week(steady, 5, 10, 1)
    among = page()
    row = among["topic"]["measure"]
    assert row["delta"] == pytest.approx(14 / 90 - 21 / 79, abs=1e-3)
    assert row["q"] > 0.5 and row["significant"] is False
    assert metric(among, "measure")["significant"] is False
    assert "got_worse" not in among["topic"]["chips"]


def test_units_newest_first_and_truncated(observe_project, config):
    refunds = make_topic(observe_project, "Refund status")
    old = add_facts(observe_project, refunds, 1, days_ago=3)
    new = add_facts(observe_project, refunds, 1, days_ago=1)
    add_facts(observe_project, refunds, 1, days_ago=2)

    found = topic_detail.topic_units(
        observe_project, refunds, window=window(), unit_ids=None, limit=2
    )

    assert found["unit"] == "sessions"
    assert found["truncated"] is True
    assert found["unit_ids"][0] == new[0].unit_id
    assert old[0].unit_id not in found["unit_ids"]
