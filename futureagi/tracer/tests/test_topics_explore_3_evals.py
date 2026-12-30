"""Explore ``evals`` (E19, F168, F169): what users got against what an eval
says, per topic."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.topics.explore import evals as view
from tracer.services.topics.explore.evals import (
    chip_for,
    choose_eval,
    eval_changed_for,
    norm_score,
    shape_evals,
    sort_key,
)

pytestmark = [pytest.mark.unit]

END = datetime(2026, 12, 9, tzinfo=UTC)
WINDOW = (END - timedelta(days=7), END)
DAYS = [date(2026, 11, 25) + timedelta(days=i) for i in range(14)]
OPTIONS = [
    {"id": "e1", "label": "Task completion", "output": "pass_fail"},
    {"id": "e2", "label": "Tone", "output": "score"},
]


def _shape(per_topic, topics, *, totals=None, options=OPTIONS, eval_id="e1", **kw):
    totals = totals or {"n": 1000, "resolved": 750, "scored": 1000, "eval_rate": 0.84}
    return shape_evals(
        per_topic=per_topic,
        project_totals=totals,
        topics=topics,
        options=options,
        eval_id=eval_id,
        default_id="e1",
        series={},
        days=DAYS,
        row_lens_id="want",
        lens_label="What users want",
        **kw,
    )


def _row(n, resolved_rate, eval_rate, scored=None):
    return {
        "n": n,
        "resolved": round(n * resolved_rate),
        "scored": n if scored is None else scored,
        "eval_rate": eval_rate,
    }


def test_chip_rules():
    # Users 14 points below, eval 5 above: missed.
    assert (
        chip_for(handoff=False, ud=-0.14, ed=0.05, n=100, scored=100) == "eval_missed"
    )
    # The eval moved a third as much or more with users: not missed.
    assert chip_for(handoff=False, ud=-0.14, ed=-0.05, n=100, scored=100) is None
    # Both 10+ points low: both low.
    assert chip_for(handoff=False, ud=-0.12, ed=-0.11, n=100, scored=100) == "both_low"
    # Too few sessions or scores: never missed.
    assert chip_for(handoff=False, ud=-0.14, ed=0.05, n=20, scored=100) is None
    assert chip_for(handoff=False, ud=-0.14, ed=0.05, n=100, scored=29) is None
    # A hand-off is never missed.
    assert (
        chip_for(handoff=True, ud=-0.3, ed=0.1, n=100, scored=100) == "handoff_expected"
    )


def test_sort_handoff_last_missed_first_then_gap():
    items = [
        {"name": "a", "chip": None, "gap": 0.5},
        {"name": "b", "chip": "handoff_expected", "gap": 0.9},
        {"name": "c", "chip": "eval_missed", "gap": 0.1},
        {"name": "d", "chip": "eval_missed", "gap": 0.3},
        {"name": "e", "chip": "both_low", "gap": 0.6},
    ]
    assert [i["name"] for i in sorted(items, key=sort_key)] == ["d", "c", "e", "a", "b"]


def test_default_eval_has_most_scored_facts_and_unknown_falls_back():
    assert choose_eval(OPTIONS, {"e1": 10, "e2": 40}, None) == ("e2", "e2")
    assert choose_eval(OPTIONS, {"e1": 10, "e2": 40}, "e1") == ("e1", "e2")
    assert choose_eval(OPTIONS, {"e1": 10, "e2": 40}, "nope") == ("e2", "e2")
    # Ties go by label.
    assert choose_eval(OPTIONS, {}, None) == ("e1", "e1")
    assert choose_eval([], {}, "e1") == (None, None)


def test_a_score_above_one_is_a_percent():
    assert norm_score(0.82) == pytest.approx(0.82)
    assert norm_score(82) == pytest.approx(0.82)
    assert norm_score(None) is None
    assert norm_score("x") is None
    assert view._rate_of({"scored": 2, "score_sum": 170}, OPTIONS[1]) == pytest.approx(
        0.85
    )
    assert view._rate_of({"scored": 4, "passed": 3}, OPTIONS[0]) == pytest.approx(0.75)


def test_the_answer_and_the_more_count():
    per_topic = {
        "t1": _row(400, 0.61, 0.89),
        "t2": _row(200, 0.62, 0.86),
        "t3": _row(100, 0.66, 0.85),
        "t4": _row(300, 0.80, 0.86),
    }
    topics = {
        "t1": {"name": "Refund status"},
        "t2": {"name": "Change delivery address"},
        "t3": {"name": "Promo"},
        "t4": {"name": "Track"},
    }
    out = _shape(per_topic, topics)
    assert out["answer"]["text"] == "Refund status · eval 89% vs resolved 61% · +2 more"
    assert out["answer"]["tone"] == "bad"
    assert [i["chip"] for i in out["items"]][:3] == ["eval_missed"] * 3
    assert out["items"][0]["name"] == "Refund status"
    assert out["extra"]["more_tracking"] == 1
    assert out["extra"]["eval_id"] == "e1"
    assert out["extra"]["evals"] == [
        {"id": "e1", "label": "Task completion", "default": True},
        {"id": "e2", "label": "Tone", "default": False},
    ]
    assert out["extra"]["project"] == {"outcome_rate": 0.75, "eval_rate": 0.84}
    assert out["scope_tag"] == "What users want · Task completion"

    long_name = {
        "t1": {"name": "Change my delivery address please"},
        **{k: v for k, v in topics.items() if k != "t1"},
    }
    longer = _shape(per_topic, long_name)
    assert "more" not in longer["answer"]["text"]


def test_other_gets_no_chip_and_never_leads():
    # Other's users dropped and its eval did not: it would be the lead miss
    # (and a "Both low" tile elsewhere), but it is no kind of request.
    per_topic = {
        "o": _row(900, 0.40, 0.95),
        "t1": _row(400, 0.61, 0.89),
        "t2": _row(300, 0.60, 0.70),
    }
    topics = {
        "o": {"name": "Other"},
        "t1": {"name": "Refund status"},
        "t2": {"name": "Cancel"},
    }
    out = _shape(per_topic, topics)
    names = [i["name"] for i in out["items"]]
    assert names[0] == "Refund status"
    assert names[-1] == "Other"
    other = next(i for i in out["items"] if i["name"] == "Other")
    assert other["chip"] is None
    assert out["answer"]["text"] == "Refund status · eval 89% vs resolved 61%"

    alone = _shape({"o": _row(900, 0.40, 0.95)}, {"o": {"name": " other "}})
    assert alone["items"][0]["chip"] is None
    assert alone["answer"]["text"] == "Task completion · no blind spots"


def test_no_miss_reads_no_blind_spots():
    out = _shape({"t1": _row(400, 0.76, 0.85)}, {"t1": {"name": "Track"}})
    assert out["answer"]["text"] == "Task completion · no blind spots"
    assert out["answer"]["tone"] == "good"


def test_a_topic_page_answers_for_its_one_topic_in_the_designs_words():
    """The topic page's chart (explore.js t2Card): the two numbers when the
    eval missed, else that it tracks outcomes, or a faded hand-off."""
    missed = _shape(
        {"t1": _row(400, 0.61, 0.89)},
        {"t1": {"name": "Refund status"}},
        topic_scoped=True,
    )
    assert missed["answer"]["text"] == "Resolved 61% · eval 89%"
    assert missed["answer"]["tone"] == "bad"
    assert [p["text"] for p in missed["answer"]["parts"] if p.get("strong")] == [
        "61%",
        "89%",
    ]

    tracks = _shape(
        {"t1": _row(400, 0.76, 0.85)}, {"t1": {"name": "Track"}}, topic_scoped=True
    )
    assert tracks["answer"]["text"] == "No gap · eval tracks outcomes"
    assert tracks["answer"]["tone"] == "good"

    both_low = _shape(
        {"t1": _row(400, 0.12, 0.37)},
        {"t1": {"name": "Cancel subscription"}},
        topic_scoped=True,
    )
    assert both_low["items"][0]["chip"] == "both_low"
    assert both_low["answer"]["text"] == "No gap · eval tracks outcomes"

    # The page takes the overview's verdict for its topic (the prototype's
    # t2Card reads the same evalRows flag): 3% resolved against an eval
    # passing 54% fell with users, so both say "Both low", never one a miss.
    wide = _shape(
        {"t1": _row(400, 0.03, 0.54)},
        {"t1": {"name": "Said it was done but the tool failed"}},
        topic_scoped=True,
    )
    overview = _shape(
        {"t1": _row(400, 0.03, 0.54)},
        {"t1": {"name": "Said it was done but the tool failed"}},
    )
    assert wide["items"][0]["chip"] == overview["items"][0]["chip"] == "both_low"
    assert wide["answer"]["text"] == "No gap · eval tracks outcomes"

    handoff = _shape(
        {"t1": _row(400, 0.2, 0.9)},
        {"t1": {"name": "Speak to a nurse", "expected_handoff": True}},
        topic_scoped=True,
    )
    assert handoff["answer"]["text"] == "Hand-off expected · eval drawn faded"

    # A topic the eval scores nothing of says so, not "no blind spots".
    unscored = _shape(
        {"t1": _row(400, 0.61, None, scored=0)},
        {"t1": {"name": "Refund status"}},
        topic_scoped=True,
    )
    assert unscored["items"] == []
    assert unscored["answer"]["text"] == "Task completion · no results for this topic"
    assert unscored["state"] == "weak"


def test_no_eval_options_cannot_draw():
    out = _shape({}, {}, options=[], eval_id=None)
    assert out["state"] == "cannot_draw"
    assert out["answer"]["text"] == "No evals score these sessions"
    assert out["note"] == "Add an eval in Evals to compare it with users."


def test_options_without_results_say_so():
    out = _shape(
        {}, {}, totals={"n": 100, "resolved": 70, "scored": 0, "eval_rate": None}
    )
    assert out["state"] == "cannot_draw"
    assert out["answer"]["text"] == "No eval results in this window"


def test_series_default_to_14_null_days():
    out = _shape({"t1": _row(400, 0.76, 0.85)}, {"t1": {"name": "Track"}})
    series = out["items"][0]["series"]
    assert len(series) == 14
    assert series[0] == {"date": "2026-11-25", "outcome": None, "eval": None}


def test_series_from_day_counts_leave_empty_days_null():
    per_day = {DAYS[3]: {"n": 10, "resolved": 6, "scored": 10, "passed": 9}}
    series = view._series_from(per_day, DAYS, OPTIONS[0])
    assert len(series) == 14
    assert series[3] == {"date": "2026-11-28", "outcome": 0.6, "eval": 0.9}
    assert series[4]["outcome"] is None and series[4]["eval"] is None


def test_eval_changed_takes_the_latest_event_of_the_eval(monkeypatch):
    from tracer.services.why import events

    found = {
        "events": [
            {
                "label": "Tone v3",
                "at": END - timedelta(days=9),
                "diff": {"config_id": "e2"},
            },
            {
                "label": "Tone v4",
                "at": END - timedelta(days=3),
                "diff": {"config_id": "e2"},
            },
            {
                "label": "Other",
                "at": END - timedelta(days=1),
                "diff": {"config_id": "e9"},
            },
        ]
    }
    monkeypatch.setattr(events, "collect", lambda *a, **k: found)
    project = SimpleNamespace(id=uuid.uuid4())
    changed = eval_changed_for(project, END - timedelta(days=14), END, "e2")
    assert changed["label"] == "Tone v4"
    assert changed["at"].startswith("2026-12-06")

    def boom(*a, **k):
        raise RuntimeError("no why")

    monkeypatch.setattr(events, "collect", boom)
    assert eval_changed_for(project, END - timedelta(days=14), END, "e2") is None


def test_bridge_reads_eval_results_for_the_runs_units(monkeypatch):
    from tracer.services.topics import store, unit_data

    project = SimpleNamespace(id=uuid.uuid4())
    run = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project.id,
        result={"categories": [{"id": "c1", "name": "Refund status", "level": 1}]},
    )
    at = datetime(2026, 12, 1, 10, tzinfo=UTC)
    facts = [
        {
            "unit_id": f"u{i}",
            "started_at": at,
            "topic_id": "c1",
            "outcome": "resolved" if i < 3 else "unresolved",
        }
        for i in range(10)
    ]
    monkeypatch.setattr(store, "report_facts", lambda run_, lens: facts, raising=False)
    seen = {}

    def evals_for_units(project_id, unit, unit_ids, window):
        seen.update(unit=unit, ids=list(unit_ids), window=window)
        return {f"u{i}": {"e1": {"passed": True}} for i in range(10)}

    monkeypatch.setattr(unit_data, "evals_for_units", evals_for_units, raising=False)
    monkeypatch.setattr(view, "eval_options", lambda project_: OPTIONS[:1])
    out = view.compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"run": run, "eval_id": "e1"},
        source="insights_report",
    )
    assert seen["unit"] == "sessions"
    assert len(seen["ids"]) == 10
    assert seen["window"][0] == datetime(2026, 12, 1, tzinfo=UTC)
    assert seen["window"][1] == datetime(2026, 12, 2, tzinfo=UTC)
    item = out["items"][0]
    assert item["name"] == "Refund status"
    assert item["eval_rate"] == pytest.approx(1.0)
    assert item["outcome_rate"] == pytest.approx(0.3)
    assert item["series"][-1]["date"] == "2026-12-01"
    assert out["extra"]["sample"]["n"] == 10


# ---------------------------------------------------------------- live (DB)


def _fact(project, at, outcome, evals):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=str(uuid.uuid4()),
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="",
        lens_readings={},
        outcome=outcome,
        sentiment=None,
        feeling="",
        failure_present=False,
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=None,
        metrics={},
        attrs={},
        evals=evals,
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


def _assign(project, fact, topic, sub_topic=None):
    from tracer.models.topics import TopicAssignment

    TopicAssignment.objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=fact.unit_id,
        started_at=fact.started_at,
        topic=topic,
        sub_topic=sub_topic,
        assigned_by="centroid",
        taxonomy_version=1,
    )


@pytest.mark.django_db
def test_live_pass_rates_scores_and_topic_narrowing(observe_project, monkeypatch):
    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    pf, sc = str(uuid.uuid4()), str(uuid.uuid4())
    options = [
        {"id": pf, "label": "Task completion", "output": "pass_fail"},
        {"id": sc, "label": "Tone", "output": "score"},
    ]
    monkeypatch.setattr(view, "eval_options", lambda project_: options)
    monkeypatch.setattr(view, "eval_changed_for", lambda *a, **k: None)
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    track = Topic.objects.create(project=project, lens="want", name="Track order")
    at = END - timedelta(days=2)
    for i in range(40):
        fact = _fact(
            project,
            at,
            "resolved" if i < 20 else "unresolved",
            {pf: {"passed": i < 36}, sc: {"score": 90}},
        )
        _assign(project, fact, refund)
    for i in range(40):
        fact = _fact(
            project,
            at,
            "resolved" if i < 36 else "unresolved",
            {pf: {"passed": i < 36}},
        )
        _assign(project, fact, track)

    out = view.compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"eval_id": pf},
        source="live",
    )
    by_name = {i["name"]: i for i in out["items"]}
    assert by_name["Refund status"]["eval_rate"] == pytest.approx(0.9)
    assert by_name["Refund status"]["outcome_rate"] == pytest.approx(0.5)
    assert by_name["Refund status"]["chip"] == "eval_missed"
    assert out["items"][0]["name"] == "Refund status"
    assert out["extra"]["project"]["outcome_rate"] == pytest.approx(56 / 80)
    day = next(
        p for p in by_name["Refund status"]["series"] if p["outcome"] is not None
    )
    assert day["eval"] == pytest.approx(0.9)

    scored = view.compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=str(refund.id),
        params={"eval_id": sc},
        source="live",
    )
    assert [i["name"] for i in scored["items"]] == ["Refund status"]
    assert scored["items"][0]["eval_rate"] == pytest.approx(0.9)
    assert scored["extra"]["eval_id"] == sc
    # The topic's own rows and days are read, and it answers for itself;
    # its chip is still judged against the whole project.
    assert scored["answer"]["text"] == "Resolved 50% · eval 90%"
    assert scored["extra"]["project"]["outcome_rate"] == pytest.approx(56 / 80)
    assert any(day["outcome"] is not None for day in scored["items"][0]["series"])


@pytest.mark.django_db
def test_topic_pages_of_one_window_read_the_project_figures_once(
    observe_project, monkeypatch
):
    """Each topic page's chart is judged against the same project figures:
    the next topic of the window reads only its own rows, and the project's
    own card still reads them afresh. A batch read between two topics' charts
    is in the project's figures too, as it is in the second topic's own."""
    from django.core.cache import cache

    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    pf = str(uuid.uuid4())
    options = [{"id": pf, "label": "Task completion", "output": "pass_fail"}]
    monkeypatch.setattr(view, "eval_options", lambda project_: options)
    monkeypatch.setattr(view, "eval_changed_for", lambda *a, **k: None)
    reads = []
    real = view._scored_per_option

    def counted(*args, **kwargs):
        reads.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(view, "_scored_per_option", counted)
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    track = Topic.objects.create(project=project, lens="want", name="Track order")
    at = END - timedelta(days=2)
    for topic, resolved in ((refund, 20), (track, 36)):
        for i in range(40):
            fact = _fact(
                project,
                at,
                "resolved" if i < resolved else "unresolved",
                {pf: {"passed": i < 36}},
            )
            _assign(project, fact, topic)
    cache.clear()

    def chart(topic_id):
        return view.compute(
            project,
            lens="want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            topic_id=topic_id,
            params={},
            source="live",
        )

    first = chart(str(refund.id))
    second = chart(str(track.id))
    assert len(reads) == 1
    assert [i["name"] for i in first["items"]] == ["Refund status"]
    assert [i["name"] for i in second["items"]] == ["Track order"]
    assert first["extra"]["project"] == second["extra"]["project"]
    assert second["extra"]["project"]["outcome_rate"] == pytest.approx(56 / 80)

    chart(None)
    assert len(reads) == 2

    for _ in range(20):
        fact = _fact(
            project, at + timedelta(hours=1), "unresolved", {pf: {"passed": False}}
        )
        _assign(project, fact, track)
    third = chart(str(track.id))
    assert third["items"][0]["outcome_rate"] == pytest.approx(36 / 60)
    assert third["extra"]["project"]["outcome_rate"] == pytest.approx(56 / 100)
    assert third["extra"]["project"]["eval_rate"] == pytest.approx(72 / 100)
    assert len(reads) == 3


@pytest.mark.django_db
def test_a_sub_topic_page_reads_its_own_rows(observe_project, monkeypatch):
    """A sub-topic's page answers for the sub-topic, with its own sessions,
    rates and days, never its parent's; the chip is still judged against
    the whole project."""
    from django.core.cache import cache

    from tracer.models.topics import Topic, TopicConfig
    from tracer.services.topics.explore import moved

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    pf = str(uuid.uuid4())
    options = [{"id": pf, "label": "Task completion", "output": "pass_fail"}]
    monkeypatch.setattr(view, "eval_options", lambda project_: options)
    monkeypatch.setattr(view, "eval_changed_for", lambda *a, **k: None)
    parent = Topic.objects.create(project=project, lens="want", name="Billing")
    sub = Topic.objects.create(
        project=project, lens="want", name="Refund status", parent=parent
    )
    at = END - timedelta(days=2)
    for i in range(40):
        fact = _fact(
            project,
            at,
            "resolved" if i < 4 else "unresolved",
            {pf: {"passed": i < 36}},
        )
        _assign(project, fact, parent, sub)
    for i in range(200):
        fact = _fact(
            project,
            at,
            "resolved" if i < 160 else "unresolved",
            {pf: {"passed": i < 160}},
        )
        _assign(project, fact, parent)
    cache.clear()

    def chart(topic_id):
        return view.compute(
            project,
            lens="want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            topic_id=topic_id,
            params={"eval_id": pf},
            source="live",
        )

    page = chart(str(sub.id))
    assert [i["topic_id"] for i in page["items"]] == [str(sub.id)]
    item = page["items"][0]
    assert item["name"] == "Refund status"
    assert item["sessions"] == 40
    assert item["outcome_rate"] == pytest.approx(0.10)
    assert item["eval_rate"] == pytest.approx(0.90)
    assert item["chip"] == "eval_missed"
    assert page["answer"]["text"] == "Resolved 10% · eval 90%"
    day = next(p for p in item["series"] if p["outcome"] is not None)
    assert day["eval"] == pytest.approx(0.9)
    assert page["extra"]["project"]["outcome_rate"] == pytest.approx(164 / 240)
    assert page["extra"]["total"] == 240

    whole = chart(str(parent.id))
    assert [i["topic_id"] for i in whole["items"]] == [str(parent.id)]
    assert whole["items"][0]["sessions"] == 240
    assert whole["items"][0]["outcome_rate"] == pytest.approx(164 / 240)
    assert whole["items"][0]["chip"] is None

    # The parent page's sub-topic breakdown counts the sub-topic the same.
    config = moved.load_config(project)
    rows = moved.gather_rows(
        project,
        config,
        "want",
        WINDOW,
        None,
        "resolution_rate",
        topic_id=str(parent.id),
    )
    [own] = [r for r in rows if r["topic_id"] == str(sub.id)]
    assert own["n"] == item["sessions"]

    # A sub-topic merged into it counts under it, and its page reads as it.
    merged = Topic.objects.create(
        project=project,
        lens="want",
        name="Refund delay",
        parent=parent,
        status="merged",
        merged_into=sub,
    )
    for _ in range(10):
        fact = _fact(project, at, "unresolved", {pf: {"passed": True}})
        _assign(project, fact, parent, merged)
    assert chart(str(sub.id))["items"][0]["sessions"] == 50
    as_target = chart(str(merged.id))
    assert [i["topic_id"] for i in as_target["items"]] == [str(sub.id)]
    assert as_target["items"][0]["sessions"] == 50

    # A hidden sub-topic's page lists nothing, never its parent's row.
    sub.status = "hidden"
    sub.save(update_fields=["status"])
    hidden = chart(str(sub.id))
    assert hidden["items"] == []
    assert hidden["state"] == "weak"
