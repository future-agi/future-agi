"""Explore ``silent`` (E19, F166, F167): struggles with few errors logged."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.topics.explore.silent import (
    BASIC_NOTE,
    TITLE,
    compute,
    default_signal,
    is_silent,
    shape_silent,
)

pytestmark = [pytest.mark.unit]

NAMES = {"want": "What users want", "short": "Where AI falls short"}
END = datetime(2026, 12, 9, tzinfo=UTC)
WINDOW = (END - timedelta(days=7), END)


def _row(n, err=0, **signals):
    row = {"n": n, "err": err, "no_tool": 0, "basic": 0}
    for key in ("reasked", "corrected", "left_mid", "asked_human"):
        row[key] = signals.get(key, 0)
    row["no_tool"] = signals.get("no_tool", 0)
    return row


# The window's facts: 4% errors over 1,000.
AVG = _row(1000, err=40, reasked=110, corrected=50, left_mid=30, asked_human=60)
# Each grouping's baseline, as the Topics list reads it: 11% re-asked.
BASE = {"reasked": 0.11, "corrected": 0.05, "left_mid": 0.03, "asked_human": 0.06}
BASES = {"want": BASE, "short": BASE}


def _shape(
    stats,
    topics,
    *,
    lens="want",
    signal=None,
    previous=None,
    averages=AVG,
    bases=BASES,
):
    return shape_silent(
        stats=stats,
        previous=previous or {"want": {}, "short": {}},
        averages=averages,
        bases=bases,
        topics=topics,
        requested_lens=lens,
        signal=signal,
        lens_names=NAMES,
    )


def test_the_silent_rule():
    # 35% re-asked against an 11% baseline, no errors, 100 sessions.
    assert is_silent(_row(100, reasked=35), "reasked", BASE)
    # Errors on at most 2% of the sessions: 2 of 100 pass, 3 do not.
    assert is_silent(_row(100, err=2, reasked=35), "reasked", BASE)
    assert not is_silent(_row(100, err=3, reasked=35), "reasked", BASE)
    # 30 sessions or more.
    assert not is_silent(_row(29, reasked=15), "reasked", BASE)
    assert is_silent(_row(30, reasked=15), "reasked", BASE)
    # Twice the baseline (22%) and 10 points over it (21%): 21% fails.
    assert is_silent(_row(100, reasked=23), "reasked", BASE)
    assert not is_silent(_row(100, reasked=21), "reasked", BASE)
    # A low baseline needs +10 points, not just 2x: 4% → 14%.
    low = {**BASE, "reasked": 0.04}
    assert is_silent(_row(100, reasked=15), "reasked", low)
    assert not is_silent(_row(100, reasked=13), "reasked", low)
    # Exactly on an edge counts: 15% on 5% (+10 points), 22% on 11% (2x).
    assert is_silent(_row(100, reasked=15), "reasked", {**BASE, "reasked": 0.05})
    assert is_silent(_row(100, reasked=22), "reasked", BASE)


def test_the_view_title_is_the_registrys():
    from tracer.services.topics import explore

    assert explore.VIEW_TITLES["silent"] == TITLE == "Struggles with few errors"


def test_explore_and_the_list_agree_on_silent():
    """On a 10% re-asked baseline, A (1 error, 40% re-asked) is quiet and B
    (no error, 18% re-asked) is not, in Explore and on the Topics list."""
    from tracer.services.topics import analytics

    base = {"reasked": 0.10, "corrected": 0.0, "left_mid": 0.0, "asked_human": 0.0}
    a, b = _row(100, err=1, reasked=40), _row(100, reasked=18)
    out = _shape(
        {"want": {"a": a, "b": b}, "short": {}},
        {"want": {"a": {"name": "A"}, "b": {"name": "B"}}, "short": {}},
        signal="reasked",
        bases={"want": base, "short": base},
    )
    by_id = {i["topic_id"]: i for i in out["items"]}
    assert by_id["a"]["silent"] is True
    assert by_id["a"]["no_errors"] is False
    assert by_id["a"]["error_rate"] == pytest.approx(0.01)
    assert by_id["b"]["silent"] is False
    assert by_id["b"]["no_errors"] is True
    # The answer gives the lead's own error count, the one its row carries.
    assert by_id["a"]["errors"] == 1
    assert out["answer"]["text"] == "A · 40% re-asked · 1 error"

    def listed(row):
        group = {"n": row["n"], "errored": row["err"], "s_reasked": row["reasked"]}
        return analytics.silent_signal(group, base)

    assert listed(a) == "reasked"
    assert listed(b) is None
    for key, row in (("a", a), ("b", b)):
        assert by_id[key]["silent"] is bool(listed(row))


def test_a_hand_off_is_no_quiet_failure_in_explore_or_on_the_list():
    from tracer.services.topics import analytics

    human = _row(100, asked_human=40)
    out = _shape(
        {"want": {"h": human}, "short": {}},
        {"want": {"h": {"name": "Talk to a human", "expected_handoff": True}}},
        signal="asked_human",
    )
    assert out["items"][0]["expected"] is True
    assert out["items"][0]["silent"] is False
    group = {"n": 100, "errored": 0, "s_asked_human": 40}
    assert analytics.silent_signal(group, BASE) == "asked_human"
    assert analytics.silent_signal(group, BASE, expected_handoff=True) is None


def test_silent_rows_first_expected_hand_off_last_and_the_answer():
    stats = {
        "want": {
            "promo": _row(200, reasked=76),
            "refund": _row(300, err=30, reasked=60),
            "human": _row(100, asked_human=80),
            "track": _row(150, reasked=34),
        },
        "short": {},
    }
    topics = {
        "want": {
            "promo": {"name": "Promo code"},
            "refund": {"name": "Refund status"},
            "human": {"name": "Talk to a human", "expected_handoff": True},
            "track": {"name": "Track order"},
        },
        "short": {},
    }
    out = _shape(stats, topics, signal="reasked")
    assert [i["name"] for i in out["items"]][0] == "Promo code"
    assert out["items"][0]["silent"] is True
    assert out["items"][0]["no_errors"] is True
    assert out["answer"]["text"] == "Promo code · 38% re-asked · 0 errors"
    assert out["answer"]["tone"] == "bad"
    assert out["answer"]["value"] == pytest.approx(0.38)
    assert out["state"] == "ok"
    assert out["scope_tag"] == "What users want · Re-asked"
    assert out["extra"]["avg_signal_rate"] == pytest.approx(0.11)
    assert out["extra"]["avg_error_rate"] == pytest.approx(0.04)
    # The Measure menu's names (measures.py), so the Signal menu, the scope
    # tag and the Measure menu never name one signal two ways.
    assert [s["label"] for s in out["extra"]["signals"]] == [
        "Re-asked",
        "Corrected the agent",
        "Left mid-conversation",
        "Asked for a human",
    ]
    # Every topic stays listed; the quiet ones lead (Promo code, then Track
    # order at 23%) and the rest come under a divider.
    assert out["extra"]["silent_count"] == 2
    assert out["extra"]["others_label"] == "Other topics"
    assert [i["silent"] for i in out["items"]] == [True, True, False, False]

    asked = _shape(stats, topics, signal="asked_human")
    assert asked["items"][-1]["name"] == "Talk to a human"
    assert asked["items"][-1]["expected"] is True
    # An expected hand-off never leads the answer.
    assert "Talk to a human" not in asked["answer"]["text"]


def test_a_higher_rate_on_a_few_sessions_says_why_it_is_not_the_answer():
    stats = {
        "want": {"promo": _row(100, reasked=23), "small": _row(20, reasked=6)},
        "short": {},
    }
    topics = {
        "want": {"promo": {"name": "Promo code"}, "small": {"name": "Gift cards"}},
        "short": {},
    }
    out = _shape(stats, topics, signal="reasked")
    assert out["answer"]["text"] == "Promo code · 23% re-asked · 0 errors"
    assert out["extra"]["others_label"] == (
        "Other topics · fewer than 30 sessions is too few to judge"
    )


def test_an_expected_hand_off_never_counts_as_quiet():
    # Asking for a person on the hand-off topic is expected: it must not pick
    # the default signal, borrow rows, or hide the See link.
    stats = {
        "want": {"human": _row(100, asked_human=90)},
        "short": {"s": _row(100, corrected=40)},
    }
    topics = {
        "want": {"human": {"name": "Talk to a human", "expected_handoff": True}},
        "short": {"s": {"name": "Said tests pass"}},
    }
    assert default_signal(stats, topics, BASES) == "corrected"
    out = _shape(stats, topics, signal="asked_human")
    assert out["extra"]["borrowed_from_lens"] is None
    assert out["items"][0]["expected"] is True
    assert out["items"][0]["silent"] is False
    assert out["answer"]["text"] == "None quiet in What users want"
    assert out["extra"]["see_topic"]["signal"] == "corrected"


def test_default_signal_is_the_one_with_silent_rows_else_reasked():
    stats = {
        "want": {"a": _row(100, left_mid=40)},
        "short": {"b": _row(100, left_mid=40)},
    }
    topics = {"want": {"a": {"name": "A"}}, "short": {"b": {"name": "B"}}}
    assert default_signal(stats, topics, BASES) == "left_mid"
    out = _shape(stats, topics)
    assert out["extra"]["signal"] == "left_mid"
    quiet = {"want": {"a": _row(100, reasked=5)}, "short": {}}
    assert (
        default_signal(quiet, {"want": {"a": {"name": "A"}}, "short": {}}, BASES)
        == "reasked"
    )


def test_rows_are_borrowed_from_the_other_lens():
    stats = {
        "want": {"a": _row(100, reasked=5)},
        "short": {"s": _row(100, reasked=40)},
    }
    topics = {
        "want": {"a": {"name": "Refund"}},
        "short": {"s": {"name": "Said tests pass"}},
    }
    out = _shape(stats, topics, signal="reasked")
    assert out["extra"]["borrowed_from_lens"] == "short"
    assert out["extra"]["row_lens"] == "short"
    assert out["extra"]["requested_lens"] == "want"
    assert [i["name"] for i in out["items"]] == ["Said tests pass"]


def test_see_topic_points_at_another_signal():
    stats = {
        "want": {"a": _row(100, reasked=5)},
        "short": {"s": _row(100, corrected=40)},
    }
    topics = {
        "want": {"a": {"name": "Refund"}},
        "short": {"s": {"name": "Said tests pass"}},
    }
    out = _shape(stats, topics, signal="reasked")
    assert out["answer"]["text"] == "None quiet in What users want"
    assert out["state"] == "weak"
    see = out["extra"]["see_topic"]
    assert see["lens"] == "short"
    assert see["topic_id"] == "s"
    assert see["name"] == "Said tests pass"
    assert see["signal"] == "corrected"
    assert see["rate"] == pytest.approx(0.4)


def test_signals_take_the_project_words_and_no_divider_without_quiet_rows():
    stats = {"want": {"a": _row(100, left_mid=5)}, "short": {}}
    out = shape_silent(
        stats=stats,
        previous={"want": {}, "short": {}},
        averages=AVG,
        bases=BASES,
        topics={"want": {"a": {"name": "Booking"}}, "short": {}},
        requested_lens="want",
        signal="left_mid",
        lens_names=NAMES,
        signal_labels={
            "left_mid": "Left mid-call",
            "asked_human": "Asked for a person",
        },
    )
    labels = {s["id"]: s["label"] for s in out["extra"]["signals"]}
    assert labels["left_mid"] == "Left mid-call"
    assert labels["asked_human"] == "Asked for a person"
    assert labels["reasked"] == "Re-asked"
    assert out["scope_tag"] == "What users want · Left mid-call"
    assert out["extra"]["silent_count"] == 0
    assert out["extra"]["others_label"] is None
    assert [i["name"] for i in out["items"]] == ["Booking"]


def test_the_answer_names_the_signal_as_the_menu_does():
    # 40% left mid-way against a 3% average, no errors: quiet. The answer
    # says the signal in the words of the scope tag and the Signal menu.
    stats = {"want": {"a": _row(100, left_mid=40)}, "short": {}}
    topics = {"want": {"a": {"name": "Booking"}}, "short": {}}
    out = _shape(stats, topics, signal="left_mid")
    assert out["answer"]["text"] == "Booking · 40% left mid-conversation · 0 errors"
    assert out["scope_tag"] == "What users want · Left mid-conversation"
    calls = shape_silent(
        stats=stats,
        previous={"want": {}, "short": {}},
        averages=AVG,
        bases=BASES,
        topics=topics,
        requested_lens="want",
        signal="left_mid",
        lens_names=NAMES,
        signal_labels={"left_mid": "Left mid-call"},
    )
    assert calls["answer"]["text"] == "Booking · 40% left mid-call · 0 errors"
    assert calls["scope_tag"] == "What users want · Left mid-call"


@pytest.mark.parametrize(
    ("row", "errors", "text"),
    [
        (_row(400, err=1, reasked=160), 1, "A · 40% re-asked · 1 error"),
        (_row(1000, err=3, reasked=400), 3, "A · 40% re-asked · 3 errors"),
    ],
)
def test_the_answer_counts_the_lead_topics_errors(row, errors, text):
    # Quiet is under 0.5% errors, so a lead can have a few; the answer says
    # the same count as its item.
    stats = {"want": {"a": row}, "short": {}}
    out = _shape(stats, {"want": {"a": {"name": "A"}}, "short": {}}, signal="reasked")
    lead = out["items"][0]
    assert lead["silent"] is True
    assert lead["errors"] == errors
    assert out["answer"]["text"] == text
    count = int(out["answer"]["text"].rsplit(" · ", 1)[1].split()[0])
    assert count == lead["errors"]


def test_basic_reading_notes_behaviour_is_not_read():
    averages = dict(AVG, basic=900)
    stats = {"want": {"a": _row(100)}, "short": {}}
    out = _shape(stats, {"want": {"a": {"name": "A"}}, "short": {}}, averages=averages)
    assert out["state"] == "weak"
    assert out["note"] == BASIC_NOTE


def test_previous_signal_rate_and_no_tool():
    stats = {"want": {"a": _row(100, reasked=35, no_tool=60)}, "short": {}}
    previous = {"want": {"a": _row(50, reasked=10)}, "short": {}}
    out = _shape(stats, {"want": {"a": {"name": "A"}}, "short": {}}, previous=previous)
    item = out["items"][0]
    assert item["previous_signal_rate"] == pytest.approx(0.2)
    assert item["no_tool"] is True


def test_the_bridge_cannot_draw():
    out = compute(
        SimpleNamespace(id=uuid.uuid4()),
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="insights_report",
    )
    assert out["state"] == "cannot_draw"
    assert out["answer"]["text"] == "Turn on Topics to see quiet struggles"
    assert out["items"] == []


# ---------------------------------------------------------------- live (DB)


def _fact(project, at, **fields):
    from tracer.models.topics import TopicSessionFact

    values = {
        "unit": "sessions",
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
        "metrics": {"error_count": 0},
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
        unit_id=str(uuid.uuid4()),
        started_at=at,
        last_seen_at=at,
        read_at=at,
        **values,
    )


def _assign(project, lens, fact, topic):
    from tracer.models.topics import TopicAssignment

    TopicAssignment.objects.create(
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
def test_live_reads_signals_errors_and_the_previous_window(observe_project):
    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    promo = Topic.objects.create(project=project, lens="want", name="Promo code")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    now = END - timedelta(days=2)
    before = END - timedelta(days=10)
    for i in range(40):
        f = _fact(project, now, signals={"reasked": 1 if i < 20 else 0})
        _assign(project, "want", f, promo)
    for i in range(10):
        f = _fact(project, before, signals={"reasked": 1 if i < 2 else 0})
        _assign(project, "want", f, promo)
    for i in range(160):
        f = _fact(
            project,
            now,
            metrics={"error_count": 1 if i < 16 else 0},
            signals={"reasked": 1 if i < 8 else 0},
        )
        _assign(project, "want", f, refund)

    out = compute(
        project,
        lens="feel",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"signal": "reasked"},
        source="live",
    )
    by_name = {i["name"]: i for i in out["items"]}
    assert by_name["Promo code"]["signal_rate"] == pytest.approx(0.5)
    assert by_name["Promo code"]["error_rate"] == 0
    assert by_name["Promo code"]["previous_signal_rate"] == pytest.approx(0.2)
    assert by_name["Promo code"]["silent"] is True
    assert by_name["Refund status"]["error_rate"] == pytest.approx(0.1)
    assert out["items"][0]["name"] == "Promo code"
    assert out["extra"]["avg_signal_rate"] == pytest.approx(28 / 200)
    assert out["answer"]["text"] == "Promo code · 50% re-asked · 0 errors"


@pytest.mark.django_db
def test_too_few_to_judge_is_said_in_the_projects_own_unit(observe_project):
    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    type(project).objects.filter(pk=project.pk).update(source="simulator")
    project.refresh_from_db()
    TopicConfig.objects.create(
        project=project, enabled=True, status="live", unit="traces"
    )
    now = END - timedelta(days=2)
    for name, calls, reasked in (("Promo code", 40, 20), ("Gift cards", 10, 8)):
        found = Topic.objects.create(project=project, lens="want", name=name)
        for i in range(calls):
            signals = {"reasked": 1 if i < reasked else 0}
            _assign(
                project,
                "want",
                _fact(project, now, unit="traces", signals=signals),
                found,
            )
    # The calls sorted into no topic (Other), which the baseline counts as
    # the Topics list does: 28 re-asked of 200.
    for _ in range(150):
        _assign(project, "want", _fact(project, now, unit="traces"), None)

    out = compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"signal": "reasked"},
        source="live",
    )

    assert out["answer"]["text"].startswith("Promo code · 50% re-asked")
    assert out["extra"]["others_label"] == (
        "Other topics · fewer than 30 calls is too few to judge"
    )


@pytest.mark.django_db
def test_switching_the_signal_reads_the_counts_once(observe_project):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    promo = Topic.objects.create(project=project, lens="want", name="Promo code")
    now = END - timedelta(days=2)
    for i in range(40):
        f = _fact(
            project,
            now,
            signals={"reasked": 1 if i < 20 else 0, "corrected": 1 if i < 4 else 0},
        )
        _assign(project, "want", f, promo)

    def read(signal):
        return compute(
            project,
            lens="want",
            window=WINDOW,
            compare="prev7",
            measure_id="resolution_rate",
            unit_ids=None,
            topic_id=None,
            params={"signal": signal},
            source="live",
        )

    first = read("reasked")
    with CaptureQueriesContext(connection) as switched:
        second = read("corrected")

    # The releases counted for the data stamp are none of the card's.
    counted = [
        q
        for q in switched.captured_queries
        if "COUNT(" in q["sql"].upper() and "tracer_change_marker" not in q["sql"]
    ]
    assert counted == []
    assert first["items"][0]["signal_rate"] == pytest.approx(0.5)
    assert second["extra"]["signal"] == "corrected"
    assert second["items"][0]["signal_rate"] == pytest.approx(0.1)


def _live(project, lens):
    return compute(
        project,
        lens=lens,
        window=WINDOW,
        compare="none",
        measure_id="resolution_rate" if lens == "want" else "ended_badly",
        unit_ids=None,
        topic_id=None,
        params={"signal": "reasked"},
        source="live",
    )


def _seed(project, n, topic, *, lens="want", reasked=0, errors=0, signals=None):
    """``n`` facts in the window, the first ``reasked`` re-asked and the
    first ``errors`` with an error logged, each sorted into ``topic`` on
    ``lens`` (no lens: sorted into none)."""
    now = END - timedelta(days=2)
    for i in range(n):
        fact = _fact(
            project,
            now,
            metrics={"error_count": 1 if i < errors else 0},
            signals=signals(i) if signals else {"reasked": 1 if i < reasked else 0},
        )
        if lens:
            _assign(project, lens, fact, topic)


@pytest.mark.django_db
def test_explore_reads_the_lists_baseline(observe_project):
    """What users want is read against its own assignments, Other included;
    Where AI falls short against every unit of the window: the Topics list's
    baselines, so both say the same of every topic."""
    from tracer.models.topics import Topic, TopicConfig
    from tracer.services.topics import analytics

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    a = Topic.objects.create(project=project, lens="want", name="A")
    b = Topic.objects.create(project=project, lens="want", name="B")
    q = Topic.objects.create(project=project, lens="short", name="Q")

    def a_signals(i):
        # 40 re-asked, the last of them stored as the string "1".
        if i == 39:
            return {"reasked": "1"}
        return {"reasked": 1 if i < 39 else 0}

    _seed(project, 100, a, errors=1, signals=a_signals)
    _seed(project, 100, b, reasked=18)
    _seed(project, 400, None, reasked=2)
    _seed(project, 100, None, lens=None)
    _seed(project, 50, q, lens="short", reasked=25)

    # Want: 60 re-asked of its 600 assignments.
    want = _live(project, "want")
    by_name = {i["name"]: i for i in want["items"]}
    assert by_name["A"]["silent"] is True
    assert by_name["A"]["signal_rate"] == pytest.approx(0.40)
    assert by_name["B"]["silent"] is False
    assert want["extra"]["avg_signal_rate"] == pytest.approx(0.10)
    rows = {
        row["id"]: row
        for row in analytics.topic_rows(
            project,
            "want",
            window=WINDOW,
            compare="none",
            measure_id="resolution_rate",
            unit_ids=None,
        )
    }
    assert want["extra"]["avg_signal_rate"] == pytest.approx(
        rows[str(a.id)]["silent"]["project_rate"]
    )
    assert rows[str(b.id)]["silent"] is None

    # Falls short: 85 re-asked of the window's 750 units.
    short = _live(project, "short")
    assert short["items"][0]["name"] == "Q"
    assert short["items"][0]["silent"] is True
    assert short["extra"]["avg_signal_rate"] == pytest.approx(85 / 750)
    listed = analytics.overview(
        project,
        "short",
        window=WINDOW,
        compare="none",
        measure_id="ended_badly",
        unit_ids=None,
        sort=None,
        with_why=False,
    )
    q_row = next(row for row in listed["topics"] if row["id"] == str(q.id))
    assert short["extra"]["avg_signal_rate"] == pytest.approx(
        q_row["silent"]["project_rate"]
    )


@pytest.mark.django_db
def test_explore_counts_other_as_the_list_does(observe_project):
    """The lens's own Other topic holds its unsorted units and those of a
    hidden topic, on Explore as on the Topics list; the hidden one is not
    listed."""
    from tracer.models.topics import Topic, TopicConfig
    from tracer.services.topics import analytics

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    other = Topic.objects.create(project=project, lens="want", name="Other")
    hidden = Topic.objects.create(
        project=project, lens="want", name="H", status="hidden"
    )
    a = Topic.objects.create(project=project, lens="want", name="A")
    _seed(project, 10, other)
    _seed(project, 30, hidden, reasked=15)
    _seed(project, 100, a, reasked=40)
    _seed(project, 60, None)

    out = _live(project, "want")
    items = {i["topic_id"]: i for i in out["items"]}
    rows = {
        row["id"]: row
        for row in analytics.topic_rows(
            project,
            "want",
            window=WINDOW,
            compare="none",
            measure_id="resolution_rate",
            unit_ids=None,
        )
    }
    assert items[str(other.id)]["sessions"] == 100
    assert items[str(other.id)]["sessions"] == rows[str(other.id)]["sessions"]
    assert str(hidden.id) not in items
    assert items[str(a.id)]["sessions"] == rows[str(a.id)]["sessions"] == 100
    # 55 re-asked of the lens's 200 units, Other's 100 among them.
    assert out["extra"]["avg_signal_rate"] == pytest.approx(55 / 200)
