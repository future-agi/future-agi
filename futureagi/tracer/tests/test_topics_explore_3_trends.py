"""Explore ``trends`` (E19, F165): new, growing and fading topics over 14
days, plus the helpers explore-3's other views share."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.topics.explore import trends
from tracer.services.topics.explore.trends import (
    compute,
    live_id,
    row_lens,
    series_days,
    shape_trends,
    trend_kind,
)

pytestmark = [pytest.mark.unit]

END = datetime(2026, 12, 9, tzinfo=UTC)
DAYS = series_days((END - timedelta(days=7), END))


def _topics(*names, first_seen=None):
    return {
        f"t{i}": {"name": name, "first_seen_at": (first_seen or {}).get(name)}
        for i, name in enumerate(names)
    }


def _daily(last, this):
    """14 days: ``last`` spread over the first 7, ``this`` over the last 7."""
    a, b = divmod(last, 7)
    c, d = divmod(this, 7)
    return [a + (1 if i < b else 0) for i in range(7)] + [
        c + (1 if i < d else 0) for i in range(7)
    ]


# ---------------------------------------------------------------- pure rules


def test_row_lens_keeps_short_and_maps_everything_else_to_want():
    assert row_lens("short") == "short"
    for lens in ("want", "feel", "custom-1", None):
        assert row_lens(lens) == "want"


def test_the_14_days_end_at_the_window_end_whatever_its_length():
    for start in (END - timedelta(days=1), END - timedelta(days=30)):
        days = series_days((start, END))
        assert len(days) == 14
        assert days[-1] == date(2026, 12, 8)
        assert days[0] == date(2026, 11, 25)
    # An end inside a day closes on that day.
    assert series_days((END, END + timedelta(hours=5)))[-1] == date(2026, 12, 9)


def test_the_buckets_are_24_hours_back_from_the_window_end():
    # An end at midnight keeps the calendar days.
    shift, keys, labels = trends.window_buckets((END - timedelta(days=7), END))
    assert shift == timedelta(0)
    assert keys == labels == series_days((END - timedelta(days=7), END))
    # An end an hour after midnight: no empty last day; the last bucket is
    # the 24 hours before the end, named for the day that holds most of it.
    late = END + timedelta(hours=1)
    shift, keys, labels = trends.window_buckets((late - timedelta(days=7), late))
    assert shift == timedelta(hours=1)
    assert len(keys) == len(labels) == 14
    assert keys[-1] == labels[-1] == date(2026, 12, 8)
    assert labels[0] == date(2026, 11, 25)
    # An end late in the day names each bucket for the day it mostly covers.
    evening = END + timedelta(hours=23)
    _, keys, labels = trends.window_buckets((evening - timedelta(days=7), evening))
    assert keys[-1] == date(2026, 12, 8)
    assert labels[-1] == date(2026, 12, 9)


def test_trend_kind_is_the_topics_lists_rule():
    assert trend_kind(10, 0) == "new"
    # 30% either way, on 30 sessions or more last week.
    assert trend_kind(1300, 1000) == "grow"
    assert trend_kind(1290, 1000) == "steady"
    assert trend_kind(700, 1000) == "fade"
    assert trend_kind(710, 1000) == "steady"
    assert trend_kind(60, 29) == "few"
    assert trend_kind(18, 0, False) == "few"
    # Against the other sessions of the two weeks.
    assert trend_kind(1900, 1000, units=(9900, 6000)) == "steady"
    assert trend_kind(900, 1000, units=(9900, 6000)) == "fade"
    # And its own count went that way: the tile shows it beside the word.
    assert trend_kind(1060, 1000, units=(9900, 6000)) == "steady"
    assert trend_kind(450, 1000, units=(2700, 10000)) == "steady"
    # More than in the part of last week that is held is no growth.
    assert trend_kind(1300, 1000, whole=False) == "steady"


def test_shape_orders_new_grow_fade_steady_then_size_of_change():
    topics = _topics(
        "Cancel subscription", "Refund status", "Track order", "Promo", "Tiny"
    )
    daily = {
        "t0": _daily(0, 300),
        "t1": _daily(1000, 1400),
        "t2": _daily(1000, 600),
        "t3": _daily(500, 510),
        "t4": _daily(400, 405),
    }
    out = shape_trends(daily, topics, DAYS, "want", "What users want")
    kinds = [(i["name"], i["kind"]) for i in out["items"]]
    assert kinds == [
        ("Cancel subscription", "new"),
        ("Refund status", "grow"),
        ("Track order", "fade"),
        ("Promo", "steady"),
        ("Tiny", "steady"),
    ]
    new = out["items"][0]
    assert new["is_new"] is True and new["pct_change"] is None
    grow = out["items"][1]
    assert grow["this_week"] == 1400 and grow["last_week"] == 1000
    assert grow["pct_change"] == pytest.approx(0.4)
    assert out["extra"]["counts"] == {
        "new": 1,
        "growing": 1,
        "fading": 1,
        "steady": 2,
        "too_few": 0,
    }
    assert out["extra"]["row_lens"] == "want"
    assert len(out["extra"]["days"]) == 14
    assert out["scope_tag"] == (
        "What users want · 1 new · 1 growing · 1 fading · 2 steady"
    )
    assert out["title"] == "New, growing or fading"


def test_a_topic_first_seen_this_week_is_new_even_with_last_week_volume():
    since = END - timedelta(days=7)
    topics = _topics("Fresh", first_seen={"Fresh": END - timedelta(days=2)})
    out = shape_trends(
        {"t0": _daily(50, 60)}, topics, DAYS, "want", "What users want", new_since=since
    )
    assert out["items"][0]["kind"] == "new"
    assert out["items"][0]["is_new"] is True
    assert out["items"][0]["first_seen_at"].startswith("2026-12-07")


def test_the_answer_names_new_growing_and_drops_fading_after_two_parts():
    topics = _topics("Cancel", "Refund", "Track")
    daily = {"t0": _daily(0, 300), "t1": _daily(1000, 1400), "t2": _daily(1000, 600)}
    out = shape_trends(daily, topics, DAYS, "want", "What users want")
    assert out["answer"]["text"] == "Cancel new · Refund +40%"
    assert out["state"] == "ok"

    only_moves = shape_trends(
        {"t1": _daily(1000, 1400), "t2": _daily(1000, 600)},
        _topics("Cancel", "Refund", "Track"),
        DAYS,
        "want",
        "What users want",
    )
    assert only_moves["answer"]["text"] == "Refund +40% · Track fading"
    strong = [p["text"] for p in only_moves["answer"]["parts"] if p.get("strong")]
    assert strong == ["Refund", "+40%", "Track"]


def test_no_movement_says_every_topic_is_about_as_busy():
    out = shape_trends(
        {"t0": _daily(500, 505)}, _topics("Promo"), DAYS, "want", "What users want"
    )
    assert out["answer"]["text"] == "Every topic about as busy as last week"
    assert out["state"] == "weak"


def test_topics_with_too_few_sessions_are_not_called_steady():
    """With a filter: 0 to 18 sessions, and 14 to 20, say nothing."""

    def shown(*weeks, **extra):
        return shape_trends(
            {f"t{i}": _daily(last, this) for i, (last, this) in enumerate(weeks)},
            _topics(*(f"Topic {i}" for i in range(len(weeks)))),
            DAYS,
            "want",
            "What users want",
            # Seen before the week, so none is new.
            new_since=None,
            **extra,
        )

    out = shown((1, 18), (14, 20))
    assert [i["kind"] for i in out["items"]] == ["few", "few"]
    assert out["answer"]["text"] == (
        "Too few sessions to judge: every topic had under 30 last week"
    )
    assert out["extra"]["counts"]["too_few"] == 2
    assert out["scope_tag"].endswith("0 steady · 2 too few to judge")
    assert out["state"] == "weak"

    held = shown((14, 20), (40, 45), many="runs")
    assert held["answer"]["text"] == (
        "1 topic about as busy as last week · 1 with too few runs to judge"
    )
    together = shown((14, 20), (40, 66), units=(660, 400))
    assert together["answer"]["text"] == (
        "No topic moved more than the rest · 1 with too few sessions to judge"
        " · all sessions +65%"
    )


def test_no_volume_cannot_draw():
    out = shape_trends({}, _topics("Promo"), DAYS, "want", "What users want")
    assert out["state"] == "cannot_draw"
    assert out["answer"]["text"] == "No topic volume in these 14 days"
    assert out["items"] == []


def test_a_single_week_of_volume_moves_nothing():
    out = shape_trends(
        {"t0": _daily(0, 300), "t1": _daily(0, 120)},
        _topics("Cancel", "Promo"),
        DAYS,
        "short",
        "Where AI falls short",
    )
    assert out["state"] == "weak"
    assert [i["kind"] for i in out["items"]] == ["steady", "steady"]
    assert not any(i["rising_bad"] or i["is_new"] for i in out["items"])
    assert out["note"]


def test_rising_bad_only_on_falls_short():
    daily = {"t0": _daily(0, 100), "t1": _daily(1000, 1400)}
    short = shape_trends(
        daily, _topics("A", "B"), DAYS, "short", "Where AI falls short"
    )
    assert [i["rising_bad"] for i in short["items"]] == [True, True]
    assert short["answer"]["tone"] == "bad"
    tones = [p.get("tone") for p in short["answer"]["parts"] if p.get("strong")]
    assert "bad" in tones
    want = shape_trends(daily, _topics("A", "B"), DAYS, "want", "What users want")
    assert [i["rising_bad"] for i in want["items"]] == [False, False]
    assert want["answer"]["tone"] == "neutral"


def test_live_id_follows_merges_and_parents():
    index = {
        "a": {"status": "merged", "merged_into_id": "b", "parent_id": None},
        "b": {"status": "active", "merged_into_id": None, "parent_id": None},
        "c": {"status": "active", "merged_into_id": None, "parent_id": "b"},
        "loop": {"status": "merged", "merged_into_id": "loop", "parent_id": None},
    }
    assert live_id(index, "a") == "b"
    assert live_id(index, "c") == "b"
    assert live_id(index, "b") == "b"
    assert live_id(index, None) is None
    assert live_id(index, "missing") is None
    assert live_id(index, "loop") is None


def test_answer_helper_keeps_text_and_parts():
    out = trends.answer([trends.strong("X"), " new"], value=0.5, tone="bad")
    assert out == {
        "text": "X new",
        "value": 0.5,
        "tone": "bad",
        "parts": [{"text": "X", "strong": True}, {"text": " new"}],
    }
    assert trends.answer(["a"], tone="loud")["tone"] == "neutral"


def test_unit_label_and_voice():
    voice = SimpleNamespace(source="simulator")
    other = SimpleNamespace(source="demo")
    traces = SimpleNamespace(unit="traces")
    sessions = SimpleNamespace(unit="sessions")
    assert trends.unit_label(voice, traces) == {"one": "call", "many": "calls"}
    assert trends.unit_label(other, traces) == {"one": "run", "many": "runs"}
    assert trends.unit_label(other, sessions) == {"one": "session", "many": "sessions"}
    assert trends.is_voice(voice, traces) is True
    assert trends.is_voice(voice, sessions) is False
    assert trends.unit_of(None) == "sessions"


# ---------------------------------------------------------------- bridge


def test_bridge_counts_report_facts_by_category_and_ends_at_the_latest(monkeypatch):
    from tracer.services.topics import store

    project = SimpleNamespace(id=uuid.uuid4())
    run = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project.id,
        result={
            "categories": [
                {"id": "c1", "name": "Refund status", "level": 1},
                {"id": "c2", "name": "Track order", "level": 1},
                {"id": "c1a", "name": "Sub", "level": 2, "parent_id": "c1"},
            ]
        },
    )
    latest = datetime(2026, 12, 1, 15, tzinfo=UTC)
    facts = []
    for i in range(30):
        facts.append(
            {
                "unit_id": f"u{i}",
                "started_at": latest - timedelta(days=1),
                "topic_id": "c1",
            }
        )
    for i in range(5):
        facts.append({"unit_id": f"v{i}", "started_at": latest, "topic_id": "c2"})
    facts.append(
        {"unit_id": "old", "started_at": latest - timedelta(days=40), "topic_id": "c2"}
    )
    calls = []

    def report_facts(run_, lens):
        calls.append(lens)
        return facts

    monkeypatch.setattr(store, "report_facts", report_facts, raising=False)
    out = compute(
        project,
        lens="feel",
        window=(END - timedelta(days=7), END),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"run": run, "run_id": str(run.id)},
        source="insights_report",
    )
    assert calls == ["want"]
    assert out["extra"]["days"][-1] == "2026-12-01"
    assert out["extra"]["row_lens"] == "want"
    assert out["extra"]["sample"] == {"n": 36, "run_id": str(run.id)}
    names = {i["name"]: i for i in out["items"]}
    assert set(names) == {"Refund status", "Track order"}
    assert names["Refund status"]["this_week"] == 30
    assert names["Track order"]["daily"][-1] == 5
    # A one-week sample has no last week: nothing is called new or growing.
    assert out["state"] == "weak"
    assert {i["kind"] for i in out["items"]} == {"steady"}
    assert not any(i["is_new"] for i in out["items"])
    assert out["answer"]["text"] == "No earlier week to compare with"

    # unit_ids narrows the report's units.
    narrowed = compute(
        project,
        lens="want",
        window=(END - timedelta(days=7), END),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids={"v0", "v1"},
        topic_id=None,
        params={"run": run},
        source="insights_report",
    )
    assert [(i["name"], i["this_week"]) for i in narrowed["items"]] == [
        ("Track order", 2)
    ]


def test_bridge_without_a_run_cannot_draw():
    project = SimpleNamespace(id=uuid.uuid4())
    out = compute(
        project,
        lens="want",
        window=(END - timedelta(days=7), END),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="insights_report",
    )
    assert out["state"] == "cannot_draw"


# ---------------------------------------------------------------- live (DB)


def _fact(project, unit_id, at, **fields):
    from tracer.models.topics import TopicSessionFact

    values = {
        "user_id": "",
        "summary": "",
        "lens_readings": {},
        "outcome": "resolved",
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": {"reasked": 0, "corrected": 0, "left_mid": 0, "asked_human": 0},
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
        "reads": 1,
    }
    values.update(fields)
    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=str(unit_id),
        started_at=at,
        last_seen_at=at,
        read_at=at,
        **values,
    )


def _assign(project, lens, fact, topic):
    from tracer.models.topics import TopicAssignment

    return TopicAssignment.objects.create(
        project=project,
        lens=lens,
        fact=fact,
        unit_id=fact.unit_id,
        started_at=fact.started_at,
        topic=topic,
        assigned_by="centroid",
        taxonomy_version=1,
    )


@pytest.mark.django_db
def test_live_counts_active_topics_folds_merges_and_narrows(observe_project):
    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    old = Topic.objects.create(
        project=project,
        lens="want",
        name="Refunds (old)",
        status="merged",
        merged_into=refund,
    )
    hidden = Topic.objects.create(
        project=project, lens="want", name="Hidden", status="hidden"
    )
    sorting = Topic.objects.create(
        project=project, lens="want", name="Sorting", status="candidate"
    )
    last_week = END - timedelta(days=10)
    this_week = END - timedelta(days=2)
    ids = []
    for _ in range(3):
        f = _fact(project, uuid.uuid4(), last_week)
        _assign(project, "want", f, refund)
    for _ in range(4):
        f = _fact(project, uuid.uuid4(), this_week)
        _assign(project, "want", f, old)
        ids.append(f.unit_id)
    for topic in (hidden, sorting):
        f = _fact(project, uuid.uuid4(), this_week)
        _assign(project, "want", f, topic)
    other = _fact(project, uuid.uuid4(), this_week)
    _assign(project, "want", other, None)

    out = compute(
        project,
        lens="want",
        window=(END - timedelta(days=7), END),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    assert [(i["name"], i["last_week"], i["this_week"]) for i in out["items"]] == [
        ("Refund status", 3, 4)
    ]
    assert sum(out["items"][0]["daily"]) == 7

    narrowed = compute(
        project,
        lens="want",
        window=(END - timedelta(days=7), END),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=set(ids[:2]),
        topic_id=None,
        params={},
        source="live",
    )
    assert [(i["name"], i["this_week"], i["last_week"]) for i in narrowed["items"]] == [
        ("Refund status", 2, 0)
    ]
    # Only this week's units are left, so there is no week to compare with.
    assert narrowed["items"][0]["kind"] == "steady"
    assert narrowed["state"] == "weak"


@pytest.mark.django_db
def test_a_filter_is_read_over_the_week_before_too(observe_project, monkeypatch):
    """The hub filters come with the window's own units. This view counts two
    weeks, so it reads the filters over both, and says so when it can't."""
    from tracer.models.topics import Topic, TopicConfig
    from tracer.services.topics import scope

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    window = (END - timedelta(days=7), END)
    kept = {"before": [], "now": []}
    # Read since before the week before, which is then held whole.
    oldest = _fact(project, uuid.uuid4(), END - timedelta(days=20))
    _assign(project, "want", oldest, refund)
    for name, days_ago, n in (("before", 10, 30), ("now", 2, 60)):
        for i in range(n + 5):
            f = _fact(project, uuid.uuid4(), END - timedelta(days=days_ago))
            _assign(project, "want", f, refund)
            if i < n:
                kept[name].append(f.unit_id)
        # The filters' other sessions, as many in both weeks: Refund status
        # grew against those, not against the ones the filters leave out.
        for i in range(90):
            f = _fact(project, uuid.uuid4(), END - timedelta(days=days_ago))
            _assign(project, "want", f, None)
            if i < 60:
                kept[name].append(f.unit_id)
    filters = [{"column_id": "country", "filter_config": {"filter_value": "China"}}]
    asked = []

    def matching(project_id, unit, asked_filters, span):
        asked.append((project_id, unit, asked_filters, span))
        return {*kept["before"], *kept["now"]}

    monkeypatch.setattr(scope, "matching_unit_ids", matching)

    def read():
        return compute(
            project,
            lens="want",
            window=window,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=set(kept["now"]),
            topic_id=None,
            params={"filters": filters},
            source="live",
        )

    out = read()
    assert asked == [
        (str(project.id), "sessions", filters, (END - timedelta(days=14), END))
    ]
    item = out["items"][0]
    assert (item["last_week"], item["this_week"], item["kind"]) == (30, 60, "grow")
    assert out["extra"]["counts"]["growing"] == 1

    def refuse(*_):
        raise scope.ScopeUnavailable("took too long")

    monkeypatch.setattr(scope, "matching_unit_ids", refuse)
    unread = read()
    assert (unread["state"], unread["items"][0]["this_week"]) == ("weak", 60)
    assert unread["note"] == "These filters could not be read for the week before."


@pytest.mark.django_db
def test_this_week_is_the_windows_week_when_it_ends_after_midnight(observe_project):
    """A window ending at 01:00 counts its own 7 days as this week, as the
    topic table does: the first hour of the window is this week, not last,
    and nothing of the empty day after the last full hour is drawn."""
    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    end = END + timedelta(hours=1)
    stamps = [
        end - timedelta(minutes=30),  # this week, its last hour
        end - timedelta(days=7) + timedelta(minutes=30),  # this week, its first hour
        end - timedelta(days=7) - timedelta(minutes=30),  # last week
        end - timedelta(days=13, hours=23),  # last week, its first hour
        end - timedelta(days=14, minutes=30),  # before the 14 days
    ]
    for at in stamps:
        _assign(project, "want", _fact(project, uuid.uuid4(), at), refund)

    out = compute(
        project,
        lens="want",
        window=(end - timedelta(days=7), end),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    item = out["items"][0]
    assert (item["this_week"], item["last_week"]) == (2, 2)
    assert item["daily"][-1] == 1 and item["daily"][7] == 1
    assert item["daily"][6] == 1 and item["daily"][0] == 1
    assert out["extra"]["days"][-1] == "2026-12-08"
    assert len(out["extra"]["days"]) == 14
    # A day's 24 hours start at 01:00 here, which its date alone can't say.
    assert out["extra"]["starts_at"] == (end - timedelta(days=14)).isoformat()
