"""The Topics list's and a topic page's numbers on one fixed week, pinned.

The reads behind GET /tracer/topics/overview/ and GET /tracer/topics/<id>/
were made faster (fewer passes over the facts, a copy per window). These
tests pin what they answer on a small world that has every case the reads
fold: a merged topic, a hidden one, Other, a sub-topic, empty and repeated
user ids, a fact on the window's first instant and one on its end, a
window that does not end on a UTC day, and measures of each kind (a rate, a
mean, a percentile and an eval). They also pin how often the reads touch
the facts table, and that a second read is served from the copy.

The week ends at NOW, 2026-12-16 13:37:11 UTC; the week before is the
compare window and the 14 days to NOW the trend.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tracer.models.topics import Topic, TopicStatus
from tracer.services.topics import (
    analytics,
    changes,
    measures,
    store,
    topic_detail,
)
from tracer.services.topics.explore import moved
from tracer.tests._topics import live, topic

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 16, 13, 37, 11, tzinfo=UTC)
WINDOW = (NOW - timedelta(days=7), NOW)
EVAL_ID = "8f9c2a4e-1b3d-4c5e-9f6a-7b8c9d0e1f2a"
DAYS = [f"2026-12-{day:02d}" for day in range(3, 17)]


def at(days=0, hours=0, minutes=0):
    return NOW - timedelta(days=days, hours=hours, minutes=minutes)


def fact(project, owner, started_at, outcome="resolved", user="", **fields):
    """One reading sorted into ``owner`` (None: Other) on What users want,
    and into ``short`` on Where it falls short when given."""
    short = fields.pop("short", None)
    sub = fields.pop("sub", None)
    row = {
        "user_id": user,
        "started_at": started_at,
        "last_seen_at": started_at,
        "summary": "A session",
        "lens_readings": fields.pop("lens_readings", {}),
        "outcome": outcome,
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": fields.pop("signals", {}),
        "no_tool": fields.pop("no_tool", False),
        "silent_failure": False,
        "language": "",
        "quotes": [],
        "broke_turn": None,
        "metrics": fields.pop("metrics", {}),
        "attrs": {},
        "evals": fields.pop("evals", {}),
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started_at,
    }
    assert not fields, fields
    made = store.upsert_fact(project, "sessions", str(uuid.uuid4()), **row)
    store.assign(
        project,
        "want",
        made,
        str(owner.id) if owner is not None else None,
        sub_topic_id=str(sub.id) if sub is not None else None,
        assigned_by="centroid",
        taxonomy_version=1,
    )
    if short is not None:
        store.assign(
            project,
            "short",
            made,
            str(short.id),
            assigned_by="centroid",
            taxonomy_version=1,
        )
    return made


@pytest.fixture
def world(observe_project):
    """Topics on What users want: Refunds (with the sub-topic Partial
    refunds), Billing (Old billing merged into it), New thing (first seen
    yesterday), a hidden topic, and Other; Tool failed on Where it falls
    short."""
    cache.clear()
    project = observe_project
    live(project)
    old = at(days=30)
    refunds = topic(project, "Refunds", first_seen_at=old)
    partial = topic(project, "Partial refunds", parent=refunds, first_seen_at=old)
    billing = topic(project, "Billing", first_seen_at=old)
    topic(
        project,
        "Old billing",
        status=TopicStatus.MERGED,
        merged_into=billing,
        first_seen_at=old,
    )
    old_billing = Topic.objects.get(project=project, name="Old billing")
    hidden = topic(project, "Hidden", status=TopicStatus.HIDDEN, first_seen_at=old)
    new = topic(project, "New thing", first_seen_at=at(days=1))
    tool = topic(project, "Tool failed", lens="short", first_seen_at=old)

    def cost(usd, latency):
        return {"cost_usd": usd, "latency_ms": latency}

    # This week. Refunds: 3 of 6 resolved, users u1 u1 u2 - u3 -.
    fact(
        project,
        refunds,
        at(hours=1),
        user="u1",
        metrics=cost(0.10, 100),
        evals={EVAL_ID: {"passed": True, "score": 0.9}},
    )
    fact(
        project,
        refunds,
        at(days=1, hours=2),
        user="u1",
        metrics=cost(0.20, 200),
        evals={EVAL_ID: {"passed": False, "score": 0.2}},
    )
    fact(project, refunds, at(days=2), user="u2", metrics=cost(0.30, 300), sub=partial)
    fact(
        project,
        refunds,
        at(days=3),
        outcome="unresolved",
        metrics={"latency_ms": 400},
        signals={"reasked": 1},
        sub=partial,
        short=tool,
        lens_readings={"short": {"answer": "tool failed", "label": "Tool failed"}},
    )
    fact(
        project,
        refunds,
        at(days=6),
        outcome="escalated",
        user="u3",
        metrics={"cost_usd": 0.40, "latency_ms": 500, "error_count": 2},
        short=tool,
        lens_readings={"short": {"answer": "tool failed", "label": "Tool failed"}},
    )
    fact(
        project,
        refunds,
        WINDOW[0],
        outcome="abandoned",
        metrics=cost(0.50, 600),
        no_tool=True,
    )
    # On the window's end: not in it.
    fact(project, refunds, NOW, user="u1")
    # Billing 2 of 3, Old billing 1 of 2 (folded in).
    fact(
        project,
        billing,
        at(hours=5),
        user="u1",
        lens_readings={"short": {"answer": "", "label": ""}},
    )
    fact(project, billing, at(days=2, hours=3), outcome="unresolved", user="u4")
    fact(project, billing, at(days=4), user="u4")
    fact(project, old_billing, at(days=1), user="u5")
    fact(project, old_billing, at(days=3, hours=1), outcome="escalated")
    # Hidden and Other: 2 each, all in Other.
    fact(project, hidden, at(hours=2), user="u6")
    fact(project, hidden, at(days=2), outcome="unresolved", user="u6")
    fact(
        project,
        None,
        at(hours=3),
        outcome="unresolved",
        short=tool,
        lens_readings={"short": {"answer": "tool failed", "label": "Tool failed"}},
    )
    fact(project, None, at(days=1), user="u7")
    fact(
        project,
        new,
        at(minutes=30),
        user="u8",
        lens_readings={"short": {"answer": "none", "label": "none"}},
    )
    # The week before. Refunds 3 of 4, Billing 1 of 2, Old billing 1 of 1.
    fact(project, refunds, at(days=8), user="u1")
    fact(project, refunds, at(days=9), user="u2")
    fact(project, refunds, at(days=10))
    fact(project, refunds, at(days=13), outcome="unresolved", user="u9")
    fact(project, billing, at(days=8, hours=1), user="u1")
    fact(project, billing, at(days=12), outcome="unresolved", user="u4")
    fact(project, old_billing, at(days=9))
    # Older than both windows and the trend.
    fact(project, refunds, at(days=20))
    return {
        "project": project,
        "refunds": refunds,
        "partial": partial,
        "billing": billing,
        "new": new,
        "tool": tool,
    }


def overview(world, lens="want", measure="resolution_rate", **kwargs):
    kwargs.setdefault("compare", "prev7")
    kwargs.setdefault("unit_ids", None)
    kwargs.setdefault("sort", None)
    kwargs.setdefault("with_why", False)
    return analytics.overview(
        world["project"], lens, window=WINDOW, measure_id=measure, **kwargs
    )


def by_name(result):
    return {row["name"]: row for row in result["topics"]}


def sessions(row):
    return [point["value"] for point in row["sparkline"]]


# ── The Topics list ─────────────────────────────────────────────────────────
def test_the_list_counts_each_topic_and_folds_merged_and_hidden(world):
    result = overview(world)
    rows = by_name(result)

    assert set(rows) == {"Refunds", "Billing", "New thing"}
    refunds, billing, new = rows["Refunds"], rows["Billing"], rows["New thing"]
    assert refunds["sessions"] == 6
    assert refunds["users"] == 3
    assert refunds["outcomes"] == {
        "resolved": 3,
        "partial": 0,
        "escalated": 1,
        "unresolved": 2,
        "unclear": 0,
    }
    assert refunds["share"] == pytest.approx(6 / 16)
    assert refunds["measure"]["value"] == pytest.approx(0.5)
    assert refunds["measure"]["previous"] == pytest.approx(0.75)
    assert refunds["measure"]["delta"] == pytest.approx(-0.25)
    assert refunds["measure"]["significant"] is False
    assert refunds["cost"]["total_usd"] == pytest.approx(1.5)
    assert refunds["cost"]["per_session_usd"] == pytest.approx(0.3)
    assert refunds["has_children"] is True
    assert refunds["chips"] == ["costs_most"]

    # Old billing's units count under Billing; each user is counted once.
    assert billing["sessions"] == 5
    assert billing["users"] == 3
    assert billing["outcomes"]["resolved"] == 3
    assert billing["outcomes"]["escalated"] == 1
    assert billing["outcomes"]["unresolved"] == 1
    assert billing["measure"]["value"] == pytest.approx(0.6)
    assert billing["measure"]["previous"] == pytest.approx(2 / 3)
    assert billing["cost"] is None
    assert billing["chips"] == []

    assert new["sessions"] == 1
    assert new["users"] == 1
    assert new["measure"]["value"] == pytest.approx(1.0)
    assert new["measure"]["previous"] is None
    assert new["chips"] == ["new"]


def test_the_list_counts_other_and_totals(world):
    result = overview(world)

    # The hidden topic's 2 units and Other's own 2.
    other = result["other"]
    assert (other["sessions"], other["label"]) == (4, "Other")
    # All four topics' rows and Other's are every session.
    assert other["sessions"] + sum(t["sessions"] for t in result["topics"]) == 16
    assert other["outcomes"]["unresolved"] == 2 and other["users"] == 2
    assert result["totals"]["sessions"] == 16
    assert result["totals"]["matched_sessions"] == 16
    assert result["totals"]["measure"]["value"] == pytest.approx(9 / 16)
    assert result["totals"]["measure"]["previous"] == pytest.approx(5 / 7)
    assert result["totals"]["measure"]["delta"] == pytest.approx(9 / 16 - 5 / 7)
    assert result["no_problem"] is None and result["feelings"] is None


def aggregates(world, **kwargs):
    return analytics.topic_aggregates(
        world["project"],
        "want",
        window=WINDOW,
        unit_ids=None,
        measure_id="resolution_rate",
        _stamp="stamp",
        **kwargs,
    )


def test_a_user_in_a_merged_topic_and_its_target_counts_once(world):
    project = world["project"]
    old_billing = Topic.objects.get(project=project, name="Old billing")
    # u1 is in Billing already.
    fact(project, old_billing, at(hours=4), user="u1")

    billing = by_name(overview(world))["Billing"]
    page = detail(world, "billing")

    # u1, u4 and u5: not Billing's 2 and Old billing's 2 added.
    assert billing["users"] == 3
    assert page["topic"]["users"] == cell(page, "users")["value"] == 3


def test_a_narrowed_read_counts_a_merged_topics_users_once(world):
    project, billing = world["project"], world["billing"]
    old_billing = Topic.objects.get(project=project, name="Old billing")
    fact(project, old_billing, at(hours=4), user="u1")

    groups = aggregates(world, topic_ids=[str(billing.id)])

    assert groups[str(billing.id)]["users"] == 3


def test_a_user_in_a_hidden_topic_and_other_counts_once(world):
    # u6 is in Hidden, which counts as Other.
    fact(world["project"], None, at(hours=4), user="u6")

    # u6 and u7.
    assert overview(world)["other"]["users"] == 2


def test_hidden_users_count_once_under_the_lenss_other_topic(world):
    project = world["project"]
    other = topic(project, "Other", first_seen_at=at(days=30))
    # u6 is in Hidden too.
    fact(project, other, at(hours=4), user="u6")

    groups = aggregates(world)
    strip = analytics.topic_users(
        project, "want", other, other.id, window=WINDOW, stamp="stamp"
    )

    # u6 and u7 on the row; the page's strip counts Other's own units alone.
    assert groups[str(other.id)]["users"] == 2
    assert strip == 1


def test_a_sub_topic_read_alone_counts_its_users_once(world):
    project, partial = world["project"], world["partial"]
    old_partial = topic(
        project,
        "Old partial",
        status=TopicStatus.MERGED,
        merged_into=partial,
        first_seen_at=at(days=30),
    )
    # u2 is in Partial refunds already (as a part of Refunds).
    fact(project, old_partial, at(hours=4), user="u2")

    groups = aggregates(world, topic_ids=[str(partial.id)], under=str(partial.id))

    assert groups[str(partial.id)]["users"] == 1


def test_a_two_hop_merge_counts_under_the_live_topic_once(world):
    project, billing = world["project"], world["billing"]
    old_billing = Topic.objects.get(project=project, name="Old billing")
    older = topic(
        project,
        "Older billing",
        status=TopicStatus.MERGED,
        merged_into=old_billing,
        first_seen_at=at(days=30),
    )
    # u4 is in Billing already.
    fact(project, older, at(hours=4), user="u4")

    row = aggregates(world)[str(billing.id)]

    # Billing's 3, Old billing's 2 and Older billing's 1; u1, u4 and u5.
    assert (row["n"], row["users"]) == (6, 3)


def test_a_topic_merged_into_a_hidden_one_counts_under_other_once(world):
    project = world["project"]
    hidden = Topic.objects.get(project=project, name="Hidden")
    into_hidden = topic(
        project,
        "Into hidden",
        status=TopicStatus.MERGED,
        merged_into=hidden,
        first_seen_at=at(days=30),
    )
    # u6 is in Hidden already.
    fact(project, into_hidden, at(hours=4), user="u6")

    row = aggregates(world)[None]

    # Hidden's 2, Other's own 2 and Into hidden's 1; u6 and u7.
    assert (row["n"], row["users"]) == (5, 2)


def days_sessions(world, topic_id) -> int:
    series = analytics.daily(
        world["project"],
        "want",
        [topic_id],
        window=WINDOW,
        measure_id="resolution_rate",
        unit_ids=None,
        with_measure=False,
    )
    return sum(point["sessions"] for point in series[topic_id])


def test_the_other_topics_daily_bars_fold_as_its_row(world):
    project = world["project"]
    other = topic(project, "Other", first_seen_at=at(days=30))
    fact(project, other, at(hours=4), user="u9")
    other_id = str(other.id)

    row = aggregates(world, topic_ids=[other_id])[other_id]

    # Hidden's 2, the unsorted 2 and Other's own 1, on the row and its bars.
    assert days_sessions(world, other_id) == row["n"] == 5


def test_a_hidden_topics_own_daily_bars_keep_its_units(world):
    project = world["project"]
    hidden = Topic.objects.get(project=project, name="Hidden")
    into_hidden = topic(
        project,
        "Into hidden",
        status=TopicStatus.MERGED,
        merged_into=hidden,
        first_seen_at=at(days=30),
    )
    fact(project, into_hidden, at(hours=4), user="u6")

    # Its page reads its days by itself: Hidden's 2 and Into hidden's 1.
    assert days_sessions(world, str(hidden.id)) == 3


def test_a_narrowed_users_read_folds_into_other_as_the_row_does(world):
    project = world["project"]
    other = topic(project, "Other", first_seen_at=at(days=30))
    fact(project, other, at(hours=6), user="u9")
    other_id = str(other.id)

    users = analytics.shared_users(
        project,
        "want",
        window=WINDOW,
        unit_ids=None,
        stamp=None,
        topic_ids=[other_id],
    )
    row = aggregates(world, topic_ids=[other_id])[other_id]

    # u9 in Other, u6 hidden, u7 unsorted.
    assert users[other_id] == row["users"] == 3


def test_the_trend_counts_each_day_to_the_window_end(world):
    rows = by_name(overview(world))

    assert [point["date"] for point in rows["Refunds"]["sparkline"]] == DAYS
    assert sessions(rows["Refunds"]) == [1, 0, 0, 1, 1, 1, 1, 1, 0, 0, 1, 1, 1, 1]
    assert sessions(rows["Billing"]) == [0, 1, 0, 0, 1, 1, 0, 0, 0, 1, 1, 1, 1, 1]
    assert sessions(rows["New thing"]) == [0] * 13 + [1]


def test_a_window_ending_at_midnight_ends_its_trend_on_the_day_before():
    """The window is [start, end): an end at midnight holds nothing of the
    new day, so the trend's 14 days end the day before, not on an empty
    day drawn as 0."""
    midnight = datetime(2026, 12, 16, tzinfo=UTC)
    days = [day.isoformat() for day in analytics._days(midnight)]
    assert days == [f"2026-12-{day:02d}" for day in range(2, 16)]
    # An end inside a day still closes on that day.
    assert [day.isoformat() for day in analytics._days(NOW)] == DAYS


def test_the_list_narrowed_to_some_units(world):
    project = world["project"]
    kept = {
        f.unit_id
        for f in store.facts(project, window=WINDOW)
        if f.user_id in ("u1", "u2")
    }
    result = overview(world, unit_ids=kept)
    rows = by_name(result)

    assert result["totals"]["sessions"] == 16
    # r1 r2 r3 and b1 this week.
    assert result["totals"]["matched_sessions"] == 4
    assert rows["Refunds"]["sessions"] == 3
    assert rows["Refunds"]["share"] == pytest.approx(3 / 4)


def test_a_filter_that_keeps_no_unit_reads_an_empty_list(world):
    # Hub filters nothing matches (an attribute no session carries) narrow
    # to no unit: the list reads empty instead of failing.
    result = overview(world, unit_ids=set())

    assert result["totals"]["sessions"] == 16
    assert result["totals"]["matched_sessions"] == 0
    assert all(not row.get("sessions") for row in result["topics"])


def test_the_users_read_of_no_units_is_empty(world):
    from tracer.services.topics import store

    project = world["project"]
    qs = store.assignments(project, "want", window=WINDOW, unit_ids=set())
    assert analytics._users_by_topic(qs, project, WINDOW) == {}


@pytest.mark.parametrize(
    ("measure", "refunds", "billing"),
    [
        ("cost_per_session", 0.3, None),
        # Continuous: 500 + 0.75 x 100.
        ("latency_p95", 575.0, None),
        (f"eval:{EVAL_ID}", 0.5, None),
        ("escalation_rate", 1 / 6, 1 / 5),
    ],
)
def test_each_kind_of_measure(world, measure, refunds, billing):
    rows = by_name(overview(world, measure=measure))

    assert rows["Refunds"]["measure"]["value"] == pytest.approx(refunds)
    if billing is None:
        assert rows["Billing"]["measure"]["value"] is None
    else:
        assert rows["Billing"]["measure"]["value"] == pytest.approx(billing)


def test_the_falls_short_list_and_its_no_problem_share(world):
    result = overview(world, lens="short", measure="ended_badly")

    assert by_name(result)["Tool failed"]["sessions"] == 3
    assert result["no_problem"] == {"sessions": 2, "share": pytest.approx(2 / 16)}


def test_most_unresolved_sorts_by_the_count_left_unresolved(world):
    # Refunds left 2 unresolved, Billing 1, New thing none.
    result = overview(world, sort="unresolved")

    assert [row["name"] for row in result["topics"]] == [
        "Refunds",
        "Billing",
        "New thing",
    ]
    rows = [
        {"name": "Other", "sessions": 9, "outcomes": {"unresolved": 9}},
        {"name": "Small", "sessions": 2, "outcomes": {"unresolved": 2}},
        {"name": "Big", "sessions": 8, "outcomes": {"unresolved": 1}},
        {"name": "Tied", "sessions": 5, "outcomes": {"unresolved": 1}},
    ]
    ordered = analytics.sort_rows(rows, "unresolved", hib=True)
    assert [row["name"] for row in ordered] == ["Small", "Big", "Tied", "Other"]


# ── A topic page ────────────────────────────────────────────────────────────
def detail(world, name="refunds", **kwargs):
    kwargs.setdefault("compare", "prev7")
    kwargs.setdefault("measure_id", "resolution_rate")
    kwargs.setdefault("unit_ids", None)
    return topic_detail.detail(world["project"], world[name], window=WINDOW, **kwargs)


def cell(result, cell_id):
    return next(item for item in result["metrics"] if item["id"] == cell_id)


def test_a_topic_page_reads_its_numbers(world):
    result = detail(world)

    row = result["topic"]
    assert row["sessions"] == 6
    assert row["users"] == 3
    assert row["share"] == pytest.approx(6 / 16)
    assert cell(result, "sessions")["value"] == 6
    assert cell(result, "sessions")["previous"] == 4
    assert cell(result, "sessions")["delta"] == pytest.approx(0.5)
    assert cell(result, "measure")["value"] == pytest.approx(0.5)
    assert cell(result, "measure")["previous"] == pytest.approx(0.75)
    assert cell(result, "users")["value"] == 3
    assert cell(result, "users")["previous"] == 3
    assert cell(result, "escalated")["value"] == 1
    assert cell(result, "escalated")["previous"] == 0
    assert cell(result, "escalated")["delta"] == pytest.approx(1 / 6, abs=1e-4)
    assert cell(result, "cost_per_session")["value"] == pytest.approx(0.3)
    assert cell(result, "cost_per_session")["previous"] is None
    assert result["measure_average"] == pytest.approx(9 / 16, abs=1e-4)
    assert result["goal"] == pytest.approx(0.75)


def test_a_topic_page_reads_its_signals_and_trend(world):
    result = detail(world)

    assert result["signals"]["reasked"] == {
        "rate": pytest.approx(1 / 6, abs=1e-4),
        "project_rate": pytest.approx(1 / 16, abs=1e-4),
    }
    assert result["signals"]["corrected"] == {"rate": 0.0, "project_rate": 0.0}
    assert result["topic"]["silent_failure"] is False
    assert [p["date"] for p in result["series"]] == DAYS
    assert [p["sessions"] for p in result["series"]] == [
        1, 0, 0, 1, 1, 1, 1, 1, 0, 0, 1, 1, 1, 1,
    ]  # fmt: skip
    assert [p["measure"] for p in result["series"]] == [
        0.0, None, None, 1.0, 1.0, 1.0, 0.0, 0.0, None, None, 0.0, 1.0, 1.0, 1.0,
    ]  # fmt: skip


def test_a_topic_page_reads_its_parts_and_the_other_lens(world):
    result = detail(world)

    (part,) = result["subtopics"]
    assert part["name"] == "Partial refunds"
    assert part["sessions"] == 2
    assert part["outcomes"] == {
        "resolved": 1,
        "partial": 0,
        "escalated": 0,
        "unresolved": 1,
        "unclear": 0,
    }
    assert part["measure"] == {"value": pytest.approx(0.5), "delta": None}
    assert part["worse"] is False
    (other,) = result["cross_lens"]
    assert other["name"] == "Tool failed"
    assert other["sessions"] == 2
    assert other["share"] == pytest.approx(2 / 6, abs=1e-4)
    assert other["usual_share"] == pytest.approx(3 / 16, abs=1e-4)
    assert other["high"] is False


def test_a_topic_page_with_a_mean_measure(world):
    result = detail(world, measure_id="cost_per_session")

    assert cell(result, "measure")["value"] == pytest.approx(0.3)
    assert cell(result, "measure")["previous"] is None
    (part,) = result["subtopics"]
    assert part["measure"]["value"] == pytest.approx(0.3)


# ── How often the facts are read, and the copies ────────────────────────────
def fact_reads(queries) -> int:
    return sum(
        1
        for query in queries.captured_queries
        if "tracer_topic_session_fact" in query["sql"]
    )


def test_the_list_reads_the_facts_four_times_then_from_its_copy(world):
    with CaptureQueriesContext(connection) as cold:
        first = overview(world)
    with CaptureQueriesContext(connection) as warm:
        second = overview(world)

    # The totals, this week's topics, this week's users, last week's topics
    # and last week's total; the trend reads the assignments alone. Plus the
    # newest read, which names the copy, and the measures' sample (kept 5
    # minutes). It was 8: the count, the trend and this week's total each
    # read them too. The users are a read of their own since a distinct
    # count inside the topics' read sorted every joined row to disk.
    assert fact_reads(cold) <= 7
    assert fact_reads(warm) == 1
    assert second == first


def distinct_reads(queries) -> int:
    """Reads of distinct users: a distinct count, or the users' read of its
    own (each topic's distinct users, then counted)."""
    return sum(
        1
        for query in queries.captured_queries
        if "COUNT(DISTINCT" in query["sql"] or "SELECT DISTINCT" in query["sql"]
    )


def test_the_users_read_counts_each_topics_users_once(world):
    from tracer.services.topics import store

    project = world["project"]
    qs = store.assignments(project, "want", window=WINDOW)
    with CaptureQueriesContext(connection) as read:
        users = analytics._users_by_topic(qs, project, WINDOW)

    assert distinct_reads(read) == 1
    refunds = Topic.objects.get(project=project, name="Refunds")
    # u1 twice, u2, u3 and two without a user: three users.
    assert users[refunds.id] == 3


def test_a_new_order_is_read_from_the_copy(world):
    overview(world)
    with CaptureQueriesContext(connection) as warm:
        result = overview(world, sort="name")

    assert fact_reads(warm) == 1
    assert [row["name"] for row in result["topics"]] == [
        "Billing",
        "New thing",
        "Refunds",
    ]
    assert [row["name"] for row in overview(world, sort="sessions")["topics"]] == [
        "Refunds",
        "Billing",
        "New thing",
    ]


def test_a_switch_between_outcome_rates_reads_nothing_new(world):
    first = by_name(overview(world))
    with CaptureQueriesContext(connection) as switched:
        result = overview(world, measure="escalation_rate")
    rows = by_name(result)

    # Only the newest read (which names the copy) and the measures' sample:
    # the counts every outcome rate is read off are already kept.
    assert fact_reads(switched) <= 2
    assert distinct_reads(switched) == 0
    assert {name: row["users"] for name, row in rows.items()} == {
        name: row["users"] for name, row in first.items()
    }
    # Refunds: 1 of 6 escalated this week, 0 of 4 the week before.
    assert rows["Refunds"]["measure"]["value"] == pytest.approx(1 / 6)
    assert rows["Refunds"]["measure"]["previous"] == pytest.approx(0.0)
    # The totals: 2 escalated of 16 (Refunds, Old billing), 0 of 7 before.
    assert result["totals"]["measure"]["value"] == pytest.approx(2 / 16)
    assert result["totals"]["measure"]["previous"] == pytest.approx(0.0)


def test_a_derived_rate_reads_as_the_measures_own_aggregates_do(world):
    # The same numbers as a read of the measure's own aggregates, for a
    # topic and for the window's units.
    project, refunds = world["project"], world["refunds"]
    asg = store.assignments(project, "want", window=WINDOW).filter(topic_id=refunds.id)
    facts = store.facts(project, unit="sessions", window=WINDOW)
    for measure in ("resolution_rate", "ended_badly", "signal_reasked"):
        groups = analytics.topic_aggregates(
            project, "want", window=WINDOW, unit_ids=None, measure_id=measure
        )
        own = asg.order_by().aggregate(**measures.aggregates(measure, "fact__"))
        assert groups[str(refunds.id)]["value"] == pytest.approx(
            measures.from_aggregates(measure, own)
        )
        assert analytics.measure_over(facts, measure) == pytest.approx(
            measures.value(measure, facts)
        )


def test_a_prefetch_runs_every_read_and_survives_a_failed_one(world):
    ran = []

    def boom():
        ran.append("boom")
        raise RuntimeError("down")

    # In a transaction (as here) the reads run one after another; a failed
    # one is only logged, and the caller reads it again by itself.
    analytics.prefetch([lambda: ran.append("a"), boom, lambda: ran.append("b")])
    assert ran == ["a", "boom", "b"]


def test_the_first_read_is_the_same_after_a_prefetch(world):
    # The prefetch fills the copies the overview then reads: the numbers are
    # the ones a read with nothing kept gives.
    first = overview(world)
    cache.clear()
    project = world["project"]
    analytics.prefetch(
        [
            lambda: analytics.shared_users(
                project,
                "want",
                window=WINDOW,
                unit_ids=None,
                stamp=analytics.data_stamp(
                    analytics._latest_read(project),
                    analytics._taxonomy_version(project, "want"),
                    analytics.topics_stamp(project, "want"),
                ),
            )
        ]
    )
    assert overview(world) == first


def test_no_topic_asked_for_is_kept_apart_from_every_topic(world):
    """The change cards, too, ask for the topics that qualify, which may be
    none: that copy holds nothing, and is not the whole lens's."""
    refunds = str(world["refunds"].id)

    def read(**kwargs):
        return analytics.topic_aggregates(
            world["project"],
            "want",
            window=WINDOW,
            unit_ids=None,
            measure_id="resolution_rate",
            _stamp="stamp",
            **kwargs,
        )

    assert read(topic_ids=[]) == {}
    every = read()
    assert (every[refunds]["n"], every[refunds]["users"]) == (6, 3)
    assert read(topic_ids=[]) == {}


def test_only_topics_that_are_not_open_have_no_rows_and_no_reads(world, monkeypatch):
    hidden = Topic.objects.get(project=world["project"], name="Hidden")
    monkeypatch.setattr(analytics, "shared_read", None)
    rows = analytics.topic_rows(
        world["project"],
        "want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_ids=[str(hidden.id)],
        _context={"stamp": "stamp"},
    )
    assert rows == []


def test_the_lists_prefetch_warms_the_copy_the_list_reads(world, monkeypatch):
    """The overview's prefetch of the users keeps the folded copy the list's
    own read then takes: the users are read once."""
    project = world["project"]
    other = topic(project, "Other", first_seen_at=at(days=30))
    fact(project, other, at(hours=6), user="u9")
    counted = []
    real = analytics._users_by_topic

    def users(*args, **kwargs):
        counted.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(analytics, "_users_by_topic", users)
    every = analytics.shared_users(
        project, "want", window=WINDOW, unit_ids=None, stamp="stamp"
    )
    groups = analytics.topic_aggregates(
        project,
        "want",
        window=WINDOW,
        unit_ids=None,
        measure_id="resolution_rate",
        _stamp="stamp",
    )
    assert counted == [1]
    # u9 in Other, u6 hidden, u7 unsorted.
    assert groups[str(other.id)]["users"] == every[str(other.id)] == 3


def test_a_narrowed_prefetch_warms_the_narrowed_lists_copy(world, monkeypatch):
    project, billing = world["project"], world["billing"]
    ids = [str(billing.id)]
    counted = []
    real = analytics._users_by_topic

    def users(*args, **kwargs):
        counted.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(analytics, "_users_by_topic", users)
    every = analytics.shared_users(
        project, "want", window=WINDOW, unit_ids=None, stamp="stamp", topic_ids=ids
    )
    groups = aggregates(world, topic_ids=ids)

    assert counted == [1]
    # u1, u4 and u5.
    assert groups[ids[0]]["users"] == every[ids[0]] == 3


@pytest.mark.parametrize(
    ("name", "row_users", "strip_users"),
    [
        # u1, u2 and u3.
        ("refunds", 3, 3),
        # u2.
        ("partial", 1, 1),
        # The row: u9, u6 (hidden) and u7 (unsorted); the strip: Other's own.
        ("other", 3, 1),
    ],
)
def test_a_topic_pages_row_and_strip_read_its_users_once(
    world, monkeypatch, name, row_users, strip_users
):
    """The number strip counts the users off the copy the page's row reads,
    cold and warm, the lens's Other topic too."""
    from tracer.services.topics import hour_counts

    project = world["project"]
    if name == "other":
        world["other"] = topic(project, "Other", first_seen_at=at(days=30))
        fact(project, world["other"], at(hours=6), user="u9")
    # Counted hours, so the strip reads the users from the counts' side.
    assert hour_counts.roll_up(project.id)["left"] is None
    cache.clear()
    stripped, read = [], []
    real_strip, real_read = analytics.topic_users, analytics._users_by_topic

    def strip(*args, window, **kwargs):
        stripped.append(tuple(window))
        return real_strip(*args, window=window, **kwargs)

    def users(qs, project, window, *args, **kwargs):
        read.append(tuple(window))
        return real_read(qs, project, window, *args, **kwargs)

    monkeypatch.setattr(analytics, "topic_users", strip)
    monkeypatch.setattr(analytics, "_users_by_topic", users)
    week = tuple(WINDOW)
    page = detail(world, name)
    cold = list(read)

    # The strip asked for this week's users, and the row's read served it.
    assert week in stripped
    assert cold.count(week) == 1
    assert page["topic"]["users"] == row_users
    assert cell(page, "users")["value"] == strip_users

    again = detail(world, name)

    # Warm: nothing is read again.
    assert read == cold
    assert again["topic"]["users"] == row_users
    assert cell(again, "users")["value"] == strip_users


def topic_reads(queries) -> int:
    """Reads of the topics table itself (not its assignments or facts)."""
    table = 'FROM "tracer_topic"'
    return sum(1 for query in queries.captured_queries if table in query["sql"])


def test_the_lists_topic_reads_do_not_grow_with_merged_topics(world):
    project, billing = world["project"], world["billing"]
    with CaptureQueriesContext(connection) as one:
        aggregates(world)
    cache.clear()
    for n in range(3):
        older = topic(
            project,
            f"Older billing {n}",
            status=TopicStatus.MERGED,
            merged_into=billing,
            first_seen_at=at(days=30),
        )
        # Each in the rows read, so a lookup per merged topic would show.
        fact(project, older, at(hours=4), user=f"m{n}")
    with CaptureQueriesContext(connection) as four:
        aggregates(world)

    assert topic_reads(one) > 0
    assert topic_reads(four) == topic_reads(one)


def test_which_rates_are_read_off_the_shared_counts():
    assert analytics.derived_parts("resolution_rate") == ("o_resolved",)
    assert analytics.derived_parts("ended_badly") == ("o_escalated", "o_unresolved")
    assert analytics.derived_parts("signal_reasked") == ("s_reasked",)
    assert analytics.derived_parts("error_share") == ("hit_error",)
    for measure in ("cost_per_session", "latency_p95", "confused_share", None):
        assert analytics.derived_parts(measure) is None


def test_the_change_cards_reuse_the_lists_grouped_reads(world):
    overview(world)
    with CaptureQueriesContext(connection) as cards:
        changes.cards(
            world["project"],
            "want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            filters=[],
        )

    # The cards read their own extras, but not this week's users again.
    assert distinct_reads(cards) == 0


def test_falls_shorts_peaks_read_what_users_want_from_its_copy(world, monkeypatch):
    project = world["project"]
    # A falls-short unit in a want topic, so the peaks read both groupings.
    fact(
        project,
        world["refunds"],
        at(hours=4),
        outcome="unresolved",
        short=world["tool"],
        lens_readings={"short": {"answer": "tool failed", "label": "Tool failed"}},
    )
    overview(world)
    computed = []
    real = analytics.shared_read

    def spy(kind, project, lens, payload, compute, *, stamp):
        def counted():
            computed.append((kind, lens))
            return compute()

        return real(kind, project, lens, payload, counted, stamp=stamp)

    monkeypatch.setattr(analytics, "shared_read", spy)
    crosses = []
    real_cross = changes._cross
    monkeypatch.setattr(
        changes, "_cross", lambda *a: crosses.append(a) or real_cross(*a)
    )
    changes.cards(
        project,
        "short",
        window=WINDOW,
        compare="prev7",
        measure_id="ended_badly",
        unit_ids=None,
        filters=[],
    )

    # The want topics' counts are the want list's own read, from its copy.
    assert ("rows", "want") not in computed
    assert len(crosses) <= 1


def test_a_read_already_running_is_waited_for(world, monkeypatch):
    project = world["project"]
    stamp = "stamp"
    calls = []

    def compute():
        calls.append(1)
        return {"n": 1}

    # Another request holds the read; its copy lands while this one waits.
    raw = analytics.json.dumps(
        {"payload": {"a": 1}, "stamp": stamp}, sort_keys=True, default=str
    )
    digest = analytics.hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    key = f"{analytics.SHARED_CACHE_PREFIX}:rows:{project.pk}:want:{digest}"
    cache.add(f"{key}:running", 1, 60)

    def land(_seconds):
        cache.set(key, {"value": {"n": 2}}, 60)

    monkeypatch.setattr(analytics.time, "sleep", land)
    found = analytics.shared_read(
        "rows", project, "want", {"a": 1}, compute, stamp=stamp
    )

    assert found == {"n": 2}
    assert calls == []


def test_a_read_whose_runner_never_lands_is_read_here(world, monkeypatch):
    project = world["project"]
    monkeypatch.setattr(analytics, "SHARED_WAIT_S", 0.01)
    raw = analytics.json.dumps(
        {"payload": {"b": 1}, "stamp": "s"}, sort_keys=True, default=str
    )
    digest = analytics.hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()
    cache.add(
        f"{analytics.SHARED_CACHE_PREFIX}:rows:{project.pk}:want:{digest}:running",
        1,
        60,
    )

    found = analytics.shared_read(
        "rows", project, "want", {"b": 1}, lambda: {"n": 3}, stamp="s"
    )

    assert found == {"n": 3}
    # And it is kept for the next read.
    assert analytics.shared_read(
        "rows", project, "want", {"b": 1}, lambda: {"n": 4}, stamp="s"
    ) == {"n": 3}


def test_a_new_name_is_read_again_at_once(world):
    overview(world)
    Topic.objects.filter(pk=world["refunds"].pk).update(name="Refund requests")

    assert "Refund requests" in by_name(overview(world))


def test_what_changed_is_read_from_its_copy(world):
    def read():
        return changes.cards(
            world["project"],
            "want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            filters=[],
        )

    first = read()
    with CaptureQueriesContext(connection) as warm:
        second = read()

    assert fact_reads(warm) == 1
    assert second == first


@pytest.mark.django_db(transaction=True)
def test_a_topic_page_read_at_once_is_the_page_read_in_turn(world, monkeypatch):
    # Outside a transaction the page's parts are read at once, each in its
    # own thread and connection; one after another, they give the same page.
    at_once = detail(world)
    falls_short = detail(world, name="tool", measure_id="ended_badly")
    cache.clear()
    monkeypatch.setattr(
        analytics, "prefetch", lambda calls, **kwargs: [c() for c in calls]
    )
    assert detail(world) == at_once
    assert detail(world, name="tool", measure_id="ended_badly") == falls_short


def test_two_pages_read_the_same_part_without_waiting_for_each_other():
    """Python 3.11's cached_property locks a part for every page at once,
    so a second person's page waited for the first's read. Each page now
    locks its own: both pages are inside the same part at the same time."""
    import threading

    both_inside = threading.Barrier(2, timeout=5)
    errors: list = []

    class Page:
        @topic_detail._read_once
        def part(self):
            both_inside.wait()
            return id(self)

    pages = [Page(), Page()]

    def read(page):
        try:
            assert page.part == id(page)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=read, args=(page,)) for page in pages]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []


def test_a_part_one_page_asks_for_twice_at_once_is_read_once():
    import threading
    import time

    reads: list = []

    class Page:
        @topic_detail._read_once
        def part(self):
            reads.append(1)
            time.sleep(0.1)
            return 42

    page = Page()
    seen: list = []
    threads = [
        threading.Thread(target=lambda: seen.append(page.part)) for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert reads == [1]
    assert seen == [42, 42, 42, 42]


def test_a_page_missing_a_part_is_not_kept(world, monkeypatch):
    """A part that fails reads as empty so the page still shows, but the
    page is not kept without it: the next read tries the part again."""
    calls: list = []

    def cross_lens(ctx):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("down")
        return [{"read": "again"}]

    monkeypatch.setattr(topic_detail, "_cross_lens", cross_lens)
    first = detail(world)
    second = detail(world)

    assert first["cross_lens"] == []
    assert second["cross_lens"] == [{"read": "again"}]
    assert len(calls) == 2
    # Every other part is read as before.
    assert first["topic"]["sessions"] == second["topic"]["sessions"] == 6
    # A whole page is kept: the next read comes from its copy.
    third = detail(world)
    assert third["cross_lens"] == [{"read": "again"}]
    assert len(calls) == 2


def test_a_topics_read_starts_the_scipy_import_beside_it(world, monkeypatch):
    from tracer.services.topics import stats

    started: list = []
    monkeypatch.setattr(stats, "warm", lambda: started.append(True))
    overview(world)
    assert started == [True]
    detail(world)
    assert started == [True, True]


def test_a_topic_page_is_read_from_its_copy(world):
    first = detail(world)
    with CaptureQueriesContext(connection) as warm:
        second = detail(world)

    assert fact_reads(warm) <= 1
    assert second == first


# ── The thumbs-down rate where few sessions vote ────────────────────────────
VOTES = {at(days=3): False, at(days=4): True, at(days=6): True, at(days=10): True}


@pytest.fixture
def looked(world, monkeypatch):
    """Notes each time the thumbs-down attribute is looked for past the
    newest sessions, which hold no vote here: a pass over up to
    VOTES_MAX_UNITS facts."""
    monkeypatch.setattr(measures, "SAMPLE_SIZE", 1)
    noted: list = []
    look = measures._voted_key

    def noting(newest):
        noted.append(1)
        return look(newest)

    monkeypatch.setattr(measures, "_voted_key", noting)
    return noted


def vote(world):
    for row in store.facts(world["project"]).filter(started_at__in=list(VOTES)):
        # As the annotate drawer stores a thumbs vote: a word, not true for down.
        row.attrs = {"annotation.thumbs": "down" if VOTES[row.started_at] else "up"}
        row.save(update_fields=["attrs"])


def moved_view(world):
    return moved.compute(
        world["project"],
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="thumbs_down_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )


def test_a_page_looks_for_a_rare_vote_once(world, looked):
    """However many topics, subtopics and windows it reads the rate over,
    with the numbers each would read on its own."""
    vote(world)
    result = overview(world, measure="thumbs_down_rate", daily_measure=True)
    rows = {name: row["measure"] for name, row in by_name(result).items()}
    assert (rows["Refunds"]["value"], rows["Refunds"]["previous"]) == (0.5, 1.0)
    assert rows["Billing"]["value"] == 1.0
    assert rows["New thing"]["value"] is None
    assert result["totals"]["measure"]["value"] == pytest.approx(2 / 3)
    assert looked == [1]

    # Every other page of the window reads the one found.
    page = detail(world, measure_id="thumbs_down_rate")
    assert cell(page, "measure")["value"] == 0.5
    assert cell(page, "measure")["previous"] == 1.0
    assert [sub["measure"]["value"] for sub in page["subtopics"]] == [0.0]
    # The list's own total: 2 of the week's 3 votes, however many sessions
    # each topic has; the week before, Refunds at 100%.
    steps = moved_view(world)["extra"]
    assert (steps["start"]["value"], steps["end"]["value"]) == (1.0, 0.667)
    assert looked == [1]


@pytest.mark.parametrize("page", ["list", "cards", "topic", "moved"])
def test_each_page_looks_for_a_rare_vote_once(world, looked, page, monkeypatch):
    """Its why links too, which draw the rate over days of their own."""
    linked: list = []

    def why_refs(project, lens, rows, window, measure_id, compare):
        ids = [str(world["refunds"].id)]
        days = (at(days=21), NOW)
        linked.append(
            analytics.daily(
                project,
                lens,
                ids,
                window=days,
                measure_id="thumbs_down_rate",
                unit_ids=None,
            )
        )
        return {}

    monkeypatch.setattr(analytics, "why_refs", why_refs)
    vote(world)
    if page == "list":
        overview(world, measure="thumbs_down_rate", with_why=True)
    elif page == "cards":
        changes.cards(
            world["project"],
            "want",
            window=WINDOW,
            compare="prev7",
            measure_id="thumbs_down_rate",
            unit_ids=None,
            filters=[],
        )
    elif page == "topic":
        detail(world, measure_id="thumbs_down_rate")
    else:
        moved_view(world)
    assert linked or page == "cards"
    assert looked == [1]


@pytest.mark.parametrize("page", ["list", "topic"])
def test_a_week_with_no_vote_still_draws_the_votes_before_it(world, looked, page):
    """The 14 days drawn reach back past the week: votes only there are
    looked for on their own, the one time more a page ever looks."""
    [row] = store.facts(world["project"]).filter(started_at=at(days=10))
    row.attrs = {"annotation.thumbs": "down"}
    row.save(update_fields=["attrs"])
    if page == "list":
        result = overview(world, measure="thumbs_down_rate", daily_measure=True)
        refunds = by_name(result)["Refunds"]
        value, days = refunds["measure"]["value"], refunds["measure_daily"]
        drawn = {point["date"]: point["value"] for point in days}
        held = {point["date"]: point["value"] for point in refunds["sparkline"]}
    else:
        result = detail(world, measure_id="thumbs_down_rate")
        value = cell(result, "measure")["value"]
        days = result["series"]
        drawn = {point["date"]: point["measure"] for point in days}
        held = {point["date"]: point["sessions"] for point in days}
    assert value is None
    assert {day: n for day, n in drawn.items() if n is not None} == {"2026-12-06": 1.0}
    # The day says how many of its sessions that rate was read from: the one
    # with a vote, however many sessions there were.
    read = {point["date"]: point["readings"] for point in days}
    assert read["2026-12-06"] == 1 and held["2026-12-06"] >= 1
    assert sum(read.values()) == 1 < sum(held.values())
    assert looked == [1, 1]


def test_no_vote_at_all_is_found_once_too(world, looked):
    assert moved_view(world)["state"] == "weak"
    assert overview(world, measure="thumbs_down_rate")["totals"]["measure"] == {
        "value": None,
        "previous": None,
        "delta": None,
    }
    assert looked == [1]
    # A session read since may hold the first vote.
    row = fact(world["project"], world["new"], at(minutes=20))
    row.attrs, row.read_at = {"annotation.thumbs": "down"}, at(minutes=-1)
    row.save(update_fields=["attrs", "read_at"])
    rows = by_name(overview(world, measure="thumbs_down_rate"))
    assert rows["New thing"]["measure"]["value"] == 1.0
    assert looked == [1]
