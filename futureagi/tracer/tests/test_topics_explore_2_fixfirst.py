"""Explore "What to fix first" (E19 ``fixfirst``, F151, F156-F158).

Pure ranking and wording tests, plus ``compute`` with its reads faked (live
TopicRows, the report sample of the bridge), so no database is needed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.topics.explore import fixfirst

WEEK = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC))


def topic_row(
    tid, name, *, sessions=1000, unresolved=0, escalated=0, chips=(), value=0.8, **extra
):
    out = {
        "id": tid,
        "name": name,
        "status": "active",
        "sessions": sessions,
        "outcomes": {
            "resolved": sessions - unresolved - escalated,
            "partial": 0,
            "escalated": escalated,
            "unresolved": unresolved,
            "unclear": 0,
        },
        "measure": {"value": value},
        "chips": list(chips),
        "sorting": None,
        "expected_handoff": False,
        "first_seen_at": None,
    }
    out.update(extra)
    return out


def item(tid, name, lost, *, sessions=None, handoff=False):
    return {
        "topic_id": tid,
        "name": name,
        "lost": lost,
        "unresolved": lost,
        "no_tool_escalated": 0,
        "running_share": None,
        "fix_kind": "eval",
        "chips": ["always_low"],
        "action": {"id": "open_topic", "label": "Open topic"},
        "ranked": True,
        "sessions": sessions or lost * 2,
        "since": None,
        "expected_handoff": handoff,
    }


def project():
    return SimpleNamespace(id=uuid.uuid4(), source="")


# --------------------------------------------------------------------------
# Kinds, items, ranking
# --------------------------------------------------------------------------


def test_fix_kind_first_match_wins():
    kind = fixfirst.fix_kind
    assert kind({"chips": ["new", "no_tool", "got_worse"]}, 0.8, "want") == "new"
    assert kind({"chips": ["no_tool", "got_worse"]}, 0.8, "want") == "notool"
    assert kind({"chips": ["got_worse"]}, 0.8, "want") == "worse"
    assert kind({"chips": [], "measure": {"value": 0.86}}, 0.8, "want") == "volume"
    assert kind({"chips": [], "measure": {"value": 0.61}}, 0.8, "want") == "low"
    # falls-short rows are never "high volume"
    assert kind({"chips": [], "measure": {"value": 0.99}}, 0.1, "short") == "low"
    # lower is better: at or under the project is served as well as average
    assert (
        kind({"chips": [], "measure": {"value": 0.1}}, 0.2, "want", hib=False)
        == "volume"
    )


@pytest.mark.parametrize(
    ("kind", "fix", "chip", "action"),
    [
        ("new", "new", "new", ("open_topic", "Open topic")),
        ("notool", "tool", "no_tool", ("copy_request", "Copy feature request")),
        ("worse", "prompt", "got_worse", ("simulate_fix", "Simulate fix")),
        ("low", "eval", "always_low", ("open_topic", "Open topic")),
        ("volume", "route", "high_volume", ("open_topic", "Open topic")),
    ],
)
def test_kind_table(kind, fix, chip, action):
    out = fixfirst.item_for(
        topic_row("t", "Topic", unresolved=10), kind, unit_many="sessions"
    )
    assert out["fix_kind"] == fix
    assert out["chips"] == [chip]
    assert (out["action"]["id"], out["action"]["label"]) == action


@pytest.mark.parametrize(
    ("value", "project_value", "hib", "below"),
    [
        (0.4, 0.44, True, True),
        (0.44, 0.44, True, False),
        (0.6, 0.44, True, False),
        (0.6, 0.44, False, True),
        (None, 0.44, True, False),
        (0.4, None, True, False),
    ],
)
def test_below_average_is_only_said_of_a_topic_that_is(
    value, project_value, hib, below
):
    # The last kind of fix also takes topics with nothing to compare, and every
    # falls-short topic: "low" alone does not say it is below the average.
    row = {**topic_row("t", "Documents", unresolved=5), "measure": {"value": value}}
    assert fixfirst.is_below(row, project_value, hib=hib) is below
    out = fixfirst.item_for(row, "low", unit_many="sessions", below=below)
    assert out["chips"] == (["always_low"] if below else [])


def test_a_small_topic_is_no_high_volume():
    row = topic_row("t", "Compliance documents", unresolved=1)
    chips = {
        n: fixfirst.item_for({**row, "sessions": n}, "volume", unit_many="sessions")[
            "chips"
        ]
        for n in (6, 29, 30)
    }
    assert chips == {6: [], 29: [], 30: ["high_volume"]}


def test_silent_failure_asks_and_adds_its_chip():
    row = topic_row("t", "Promo code", unresolved=10, chips=["silent_failure"])
    out = fixfirst.item_for(row, "low", unit_many="sessions")
    assert out["chips"] == ["always_low", "silent_failure"]
    assert out["action"] == {"id": "ask", "label": "Ask these sessions"}
    calls = fixfirst.item_for(row, "low", unit_many="calls")
    assert calls["action"]["label"] == "Ask these calls"


def test_lost_counts_escalations_only_without_a_tool():
    plain = topic_row("a", "A", unresolved=100, escalated=50)
    assert fixfirst.lost_of(plain) == (100, 100, 0)
    no_tool = topic_row("b", "B", unresolved=100, escalated=50, chips=["no_tool"])
    assert fixfirst.lost_of(no_tool) == (150, 100, 50)


def test_rank_leaves_expected_handoffs_out():
    items = [
        item("a", "Cancel subscription", 500),
        item("h", "Talk to a human", 900, handoff=True),
        item("b", "Refund status", 300),
        item("z", "Nothing lost", 0),
    ]
    out, extra = fixfirst.rank(items, other_lost=200)
    ranked = [i for i in out if i["ranked"]]
    assert [i["topic_id"] for i in ranked] == ["a", "b"]
    assert extra["total_lost"] == 1000  # 500 + 300 + 200 in no topic, no hand-off
    greyed = [i for i in out if not i["ranked"]]
    assert [i["topic_id"] for i in greyed] == ["h"]
    assert greyed[0]["running_share"] is None
    assert greyed[0]["lost"] == 900
    assert extra["not_ranked"] == [{"topic_id": "h", "name": "Talk to a human"}]
    assert out.index(greyed[0]) > out.index(ranked[-1])


def test_running_share_is_monotone_and_ends_short_of_those_in_no_topic():
    items = [
        item(str(i), f"T{i}", lost) for i, lost in enumerate([400, 300, 200, 100, 50])
    ]
    out, extra = fixfirst.rank(items, other_lost=150)
    shares = [i["running_share"] for i in out]
    assert shares == sorted(shares)
    total = extra["total_lost"]
    assert total == 1200
    assert shares[-1] == pytest.approx((total - 150) / total, abs=1e-4)
    assert extra["top3_share"] == pytest.approx(900 / 1200, abs=1e-4)


def test_rank_ties_break_on_sessions_then_name():
    items = [
        item("b", "Beta", 100, sessions=500),
        item("a", "Alpha", 100, sessions=500),
        item("c", "Gamma", 100, sessions=900),
    ]
    out, _extra = fixfirst.rank(items)
    assert [i["name"] for i in out] == ["Gamma", "Alpha", "Beta"]


# --------------------------------------------------------------------------
# Answer
# --------------------------------------------------------------------------


def ranked(*losts):
    out, _extra = fixfirst.rank(
        [item(str(i), name, lost) for i, (name, lost) in enumerate(losts)]
    )
    return out


def test_answer_names_a_topic_that_is_45_percent_or_more():
    items = ranked(
        ("Refund status", 2132), ("Promo code", 1000), ("Track an order", 968)
    )
    # The design's word is "unresolved" (explore.js:835-837); lost_note says
    # the total counts no-tool escalations too.
    assert (
        fixfirst.answer_for(items, 4100, "want")["text"]
        == "Refund status · 52% of 4.1k unresolved"
    )


def test_answer_top_two_on_falls_short():
    items = ranked(
        ("Tool failed", 1500), ("No tool", 1000), ("Wrong answer", 800), ("Looped", 800)
    )
    out = fixfirst.answer_for(items, 4100, "short")
    assert out["text"] == "Top 2 · 61% of 4.1k unresolved"


def test_answer_top_three():
    items = ranked(
        ("Cancel subscription", 1200),
        ("Refund status", 800),
        ("Change address", 542),
        ("Promo", 400),
        ("Track", 300),
    )
    out = fixfirst.answer_for(items, 4100, "want")
    assert out["text"] == "Top 3 · 62% of 4.1k unresolved"
    assert out["tone"] == "neutral"
    assert out["value"] == 4100


def test_answer_with_nothing_lost():
    # The window may be a day or a month.
    assert (
        fixfirst.answer_for([], 0, "want")["text"]
        == "Nothing unresolved in this window"
    )


def test_answer_when_every_lost_unit_is_in_no_topic():
    out = fixfirst.answer_for([], 18, "want", many="runs")
    assert out["text"] == "Other · 18 runs unresolved"
    assert out["value"] == 18


def test_the_rule_sits_under_the_rows_the_answer_adds_up():
    assert fixfirst.rule_k("short") == 2
    assert fixfirst.rule_k("want") == 3


def test_compact():
    assert fixfirst.compact(4100) == "4.1k"
    assert fixfirst.compact(4000) == "4k"
    assert fixfirst.compact(820) == "820"
    assert fixfirst.compact(2_500_000) == "2.5M"


# --------------------------------------------------------------------------
# compute, live
# --------------------------------------------------------------------------


def test_compute_live(monkeypatch):
    rows = [
        topic_row(
            "a",
            "Cancel subscription",
            sessions=7369,
            unresolved=5232,
            chips=["new"],
            first_seen_at=datetime(2026, 11, 26, tzinfo=UTC),
        ),
        topic_row(
            "b",
            "Refund status",
            sessions=10473,
            unresolved=3920,
            chips=["got_worse"],
            value=0.61,
        ),
        topic_row(
            "c",
            "Change delivery address",
            sessions=4000,
            unresolved=2700,
            escalated=500,
            chips=["no_tool"],
        ),
        topic_row("d", "Track an order", sessions=20000, unresolved=2400, value=0.86),
        topic_row(
            "e",
            "Promo code",
            sessions=6000,
            unresolved=2200,
            chips=["silent_failure"],
            value=0.6,
        ),
        topic_row(
            "h",
            "Talk to a human",
            sessions=5000,
            unresolved=4000,
            expected_handoff=True,
        ),
    ]
    config = SimpleNamespace(status="live", unit="sessions", lenses=[])
    monkeypatch.setattr(fixfirst, "load_config", lambda project: config)
    monkeypatch.setattr(
        fixfirst,
        "gather_live",
        lambda *args: {
            "rows": rows,
            "project_value": 0.8,
            "hib": True,
            "other_lost": 300,
            "sessions": 60000,
        },
    )
    out = fixfirst.compute(
        project(),
        lens="want",
        window=WEEK,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    assert out["title"] == "What to fix first"
    assert out["state"] == "ok"
    items = {i["topic_id"]: i for i in out["items"]}
    assert items["a"]["fix_kind"] == "new"
    assert items["a"]["since"] == "2026-11-26"
    assert items["b"]["chips"] == ["got_worse"]
    assert items["b"]["action"]["id"] == "simulate_fix"
    assert items["c"]["lost"] == 3200
    assert items["c"]["no_tool_escalated"] == 500
    assert items["d"]["fix_kind"] == "route"
    assert items["e"]["chips"] == ["always_low", "silent_failure"]
    assert items["e"]["action"]["id"] == "ask"
    assert items["h"]["ranked"] is False
    extra = out["extra"]
    assert extra["total_lost"] == 5232 + 3920 + 3200 + 2400 + 2200 + 300
    # The two parts of "lost": unresolved (those in no topic too) and the
    # escalations on the no-tool topic.
    assert extra["total_unresolved"] == 5232 + 3920 + 2700 + 2400 + 2200 + 300
    assert extra["total_no_tool_escalated"] == 500
    assert extra["lost_note"] == (
        "Unresolved here: ended unresolved, plus escalated where the agent has no"
        " tool. Other holds only those that ended unresolved"
    )
    assert extra["not_ranked"] == [{"topic_id": "h", "name": "Talk to a human"}]
    assert extra["not_ranked_note"] == "Not ranked: Talk to a human (hand-off expected)"
    assert extra["other_lost"] == 300
    assert extra["sessions"] == 60000
    assert extra["rule_k"] == 3
    assert extra["rule_share"] == round((5232 + 3920 + 3200) / extra["total_lost"], 4)
    lost = f"{extra['total_lost']:,}"
    assert out["scope_tag"] == f"What users want · {lost} sessions unresolved"
    assert out["answer"]["text"].startswith("Top 3 · ")
    assert all("expected_handoff" not in i for i in out["items"])


def test_a_hand_off_marked_between_reads_drops_out(monkeypatch):
    # Not cached: the card's "Expected hand-off" shows on the next read.
    marked = {"value": False}

    def gather(*args):
        return {
            "rows": [
                topic_row("a", "Refund status", unresolved=300),
                topic_row(
                    "h",
                    "Talk to a human",
                    unresolved=500,
                    expected_handoff=marked["value"],
                ),
            ],
            "project_value": 0.8,
            "hib": True,
            "other_lost": 0,
            "sessions": 2000,
        }

    config = SimpleNamespace(status="live", unit="sessions", lenses=[])
    monkeypatch.setattr(fixfirst, "load_config", lambda project: config)
    monkeypatch.setattr(fixfirst, "gather_live", gather)
    p = project()
    kwargs = {
        "lens": "want",
        "window": WEEK,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "unit_ids": None,
        "topic_id": None,
        "params": {},
        "source": "live",
    }
    first = fixfirst.compute(p, **kwargs)
    assert first["extra"]["total_lost"] == 800
    marked["value"] = True
    second = fixfirst.compute(p, **kwargs)
    assert second["extra"]["total_lost"] == 300
    assert second["extra"]["not_ranked"] == [
        {"topic_id": "h", "name": "Talk to a human"}
    ]


def test_compute_live_needs_topics_on(monkeypatch):
    monkeypatch.setattr(fixfirst, "load_config", lambda project: None)
    out = fixfirst.compute(
        project(),
        lens="want",
        window=WEEK,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    assert out["state"] == "cannot_draw"


# --------------------------------------------------------------------------
# compute, bridge (report sample)
# --------------------------------------------------------------------------


def facts_for(topic_id, outcomes):
    return [
        {"unit_id": f"{topic_id}-{i}", "topic_id": topic_id, "outcome": o}
        for i, o in enumerate(outcomes)
    ]


RUN_RESULT = {
    "categories": [
        {"id": "c1", "name": "Cancel subscription", "level": 1},
        {"id": "c2", "name": "Refund status", "level": 1},
        {"id": "c6", "name": "Promo code", "level": 1},
        {"id": "c3", "name": "Other", "level": 1},
        {"id": "c4", "name": "Old topic", "level": 1, "status": "hidden"},
        {"id": "c5", "name": "A sub-topic", "level": 2},
    ],
    "changes": {
        "categories": [
            {"category_id": "c1", "is_new": True},
            {"category_id": "c2", "is_new": False},
        ]
    },
}


def test_bridge_ranks_a_report_sample(monkeypatch):
    facts = (
        facts_for("c1", ["resolved"] * 3 + ["unresolved"] * 5 + ["abandoned"] * 2)
        + facts_for(
            "c2", ["resolved"] * 7 + ["partially_resolved"] + ["unresolved"] * 2
        )
        + facts_for("c6", ["resolved"] + ["unresolved"] * 3 + ["partial"])
        + facts_for("c3", ["unresolved"] * 5)
    )
    run = SimpleNamespace(id=uuid.uuid4(), result=RUN_RESULT)
    calls = []

    def report_facts(r, lens):
        calls.append((r, lens))
        return facts

    monkeypatch.setattr(fixfirst, "load_config", lambda project: None)
    monkeypatch.setattr(fixfirst, "store", SimpleNamespace(report_facts=report_facts))
    out = fixfirst.compute(
        project(),
        lens="want",
        window=WEEK,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"run": run, "run_id": str(run.id)},
        source="insights_report",
    )
    assert calls == [(run, "want")]
    items = {i["topic_id"]: i for i in out["items"]}
    assert set(items) == {"c1", "c2", "c6"}
    assert items["c1"]["fix_kind"] == "new"
    assert items["c1"]["lost"] == 7  # unresolved and abandoned are both unresolved
    assert items["c2"]["fix_kind"] == "route"  # 70% is above the sample's 37%
    assert items["c6"]["fix_kind"] == "eval"  # 20% is below it
    assert {i["fix_kind"] for i in out["items"]} <= {"new", "route", "eval"}
    assert out["extra"]["sample"] == {"n": 30, "run_id": str(run.id)}
    # The sample's own Other category: five unresolved, beside the 12 above.
    assert out["extra"]["other_lost"] == 5
    assert out["extra"]["total_lost"] == 17


def test_bridge_without_a_run_cannot_draw(monkeypatch):
    monkeypatch.setattr(fixfirst, "load_config", lambda project: None)
    out = fixfirst.compute(
        project(),
        lens="want",
        window=WEEK,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="insights_report",
    )
    assert out["state"] == "cannot_draw"
    assert out["note"] == "No finished report to rank"


@pytest.mark.django_db
def test_everything_unresolved_holds_the_sessions_in_no_topic(observe_project):
    # The live read, not faked. Most of what real traffic leaves unresolved can
    # sit in no topic: unsorted, in a hidden topic or in one still sorting.
    from tracer.models.topics import TopicStatus
    from tracer.tests._topics import live, topic
    from tracer.tests.test_topics_overview_2_reads import fact

    project = observe_project
    live(project)
    refunds = topic(project, "Refunds", first_seen_at=WEEK[0])
    hidden = topic(project, "Old topic", status=TopicStatus.HIDDEN)
    sorting = topic(
        project,
        "Just added",
        status=TopicStatus.CANDIDATE,
        sort_progress={"started_at": "2026-12-05T00:00:00Z", "done": 1, "total": 9},
    )
    at = WEEK[0] + (WEEK[1] - WEEK[0]) / 2
    for owner, outcomes in (
        (refunds, ["unresolved"] * 2 + ["resolved"] * 3),
        (hidden, ["unresolved", "abandoned", "resolved"]),
        (sorting, ["unresolved"]),
        (None, ["unresolved"] * 4 + ["abandoned"] + ["resolved"] * 9),
    ):
        for outcome in outcomes:
            fact(project, owner, at, outcome=outcome)
    for _ in range(2):
        fact(project, None, at, outcome="escalated", no_tool=True)

    out = fixfirst.compute(
        project,
        lens="want",
        window=WEEK,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    (item,) = out["items"]
    assert (item["name"], item["lost"]) == ("Refunds", 2)
    assert item["running_share"] == 0.2
    extra = out["extra"]
    # Not the two handed over for want of a tool, as the note under it says.
    assert extra["other_lost"] == 8 and extra["total_lost"] == 10
    assert extra["lost_note"] == fixfirst.LOST_NOTE_WITH_OTHER
    assert extra["top3_share"] == extra["rule_share"] == 0.2
    assert extra["sessions"] == 25
    assert out["scope_tag"] == "What users want · 10 sessions unresolved"
    assert out["answer"]["text"] == "Top 3 · 20% of 10 unresolved"


# --------------------------------------------------------------------------
# Hub filters reach the compare window
# --------------------------------------------------------------------------

KEEP_ALL = {"column_id": "environment", "filter_config": {"filter_value": "prod"}}


def test_compute_passes_request_filters_to_gather_live(monkeypatch):
    seen = []

    def gather(*args):
        seen.append(args)
        return {
            "rows": [],
            "project_value": None,
            "hib": True,
            "other_lost": 0,
            "sessions": 0,
        }

    config = SimpleNamespace(status="live", unit="sessions", lenses=[])
    monkeypatch.setattr(fixfirst, "load_config", lambda project: config)
    monkeypatch.setattr(fixfirst, "gather_live", gather)
    kwargs = {
        "lens": "want",
        "window": WEEK,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "unit_ids": {"u1"},
        "topic_id": None,
        "source": "live",
    }
    fixfirst.compute(project(), params={"filters": [KEEP_ALL]}, **kwargs)
    fixfirst.compute(project(), params={}, **kwargs)

    assert seen[0][6] == [KEEP_ALL]
    assert seen[1][6] == []


@pytest.mark.django_db
def test_gather_live_hands_the_filters_to_topic_rows_in_a_lean_read(
    monkeypatch, observe_project
):
    asked = []

    def topic_rows(*args, **kwargs):
        asked.append(kwargs)
        return []

    monkeypatch.setattr(fixfirst, "analytics", SimpleNamespace(topic_rows=topic_rows))
    config = SimpleNamespace(status="live", unit="sessions", lenses=[])

    fixfirst.gather_live(
        observe_project, config, "want", WEEK, "prev7", {"u1"}, [KEEP_ALL]
    )
    fixfirst.gather_live(observe_project, config, "want", WEEK, "prev7", None)

    assert asked[0]["filters"] == [KEEP_ALL]
    assert asked[0]["unit_ids"] == {"u1"}
    assert asked[0]["_context"]["lean"] is True
    assert asked[1]["filters"] == []


@pytest.mark.django_db
def test_got_worse_survives_a_filter_that_keeps_every_session(
    monkeypatch, observe_project
):
    # A hub filter that keeps every session must not empty the compare week:
    # the topic that got worse stays "Got worse" with its Simulate fix.
    from django.utils import timezone

    from tracer.models.topics import TopicAssignment, TopicSessionFact
    from tracer.services.topics import scope
    from tracer.tests._topics import live, topic

    now = timezone.now().replace(microsecond=0)
    window = (now - timedelta(days=7), now)
    project = observe_project
    live(project)
    refunds = topic(project, "Refunds")

    def seed(n, resolved, at):
        for i in range(n):
            fact = TopicSessionFact.objects.create(
                project=project,
                unit="sessions",
                unit_id=str(uuid.uuid4()),
                started_at=at,
                last_seen_at=at,
                read_at=at,
                outcome="resolved" if i < resolved else "unresolved",
            )
            TopicAssignment.objects.create(
                project=project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=at,
                topic=refunds,
                assigned_by="centroid",
                taxonomy_version=1,
            )

    seed(100, 61, now - timedelta(hours=2))
    seed(100, 92, now - timedelta(days=8))

    windows = []

    def matching(project_id, unit, filters, win, limit=None):
        windows.append(tuple(win))
        return set(
            TopicSessionFact.objects.filter(
                project=project, started_at__gte=win[0], started_at__lt=win[1]
            ).values_list("unit_id", flat=True)
        )

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    current = matching(str(project.id), "sessions", [KEEP_ALL], window)
    windows.clear()
    kwargs = {
        "lens": "want",
        "window": window,
        "compare": "prev7",
        "measure_id": "resolution_rate",
        "topic_id": None,
        "source": "live",
    }

    plain = fixfirst.compute(project, unit_ids=None, params={}, **kwargs)
    filtered = fixfirst.compute(
        project, unit_ids=current, params={"filters": [KEEP_ALL]}, **kwargs
    )

    for out in (plain, filtered):
        (row,) = [i for i in out["items"] if i["topic_id"] == str(refunds.id)]
        assert row["fix_kind"] == "prompt"
        assert row["chips"][0] == "got_worse"
        assert row["action"]["id"] == "simulate_fix"
    assert (window[0] - timedelta(days=7), window[0]) in windows
