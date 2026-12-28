"""A number that held is looked up in the saved explanations only: its
normal ups and downs open from the map's Why different?, and no series or
change events are read for it."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.why import COMPLETED, WhyExplanation
from tracer.services.topics import analytics
from tracer.services.why import explain, lookup


class _Cache:
    """The lookup's cache, counting its round trips."""

    def __init__(self):
        self.kept = {}
        self.trips = 0

    def get_many(self, keys):
        self.trips += 1
        return {key: self.kept[key] for key in keys if key in self.kept}

    def set(self, key, value, timeout=None):
        self.trips += 1
        self.kept[key] = value

    def set_many(self, values, _timeout=None):
        self.trips += 1
        self.kept.update(values)


@pytest.fixture
def now():
    return timezone.now()


@pytest.fixture
def window(now):
    return {"start": now - timedelta(days=7), "end": now}


@pytest.fixture
def timed(monkeypatch):
    """The timing reads, counted; each answers a fit by timing."""
    asked = []

    def by_timing(_project, queries, _topics):
        asked.extend(query["key"] for query in queries)
        ref = lookup._ref(
            confidence=explain.TIMING_ONLY, direction="down", clickable=True, fits=1
        )
        return [lookup._Found(dict(ref), ["event"]) for _ in queries]

    monkeypatch.setattr(lookup, "_by_timing", by_timing)
    return asked


@pytest.fixture(autouse=True)
def kept(monkeypatch):
    found = _Cache()
    monkeypatch.setattr(lookup, "cache", found)
    return found


def _noise(metric, window):
    return WhyExplanation(
        id=uuid4(),
        status=COMPLETED,
        request={
            "metric": metric,
            "window": {k: v.isoformat() for k, v in window.items()},
            "scope": {},
        },
        result={"family": explain.NOISE, "verdict": {"kind": explain.NOISE}},
    )


def test_a_number_that_held_opens_its_saved_normal_ups_and_downs(
    monkeypatch, timed, window
):
    metric = {"type": "system_metric", "id": "resolution_rate"}
    saved = _noise(metric, window)
    monkeypatch.setattr(lookup, "_saved", lambda *_: [saved])
    project = SimpleNamespace(pk=uuid4())
    found = lookup.lookup(
        project, [{"key": "held", "metric": metric, **window, "saved_only": True}]
    )
    ref = found["held"]
    assert ref["explanation_id"] == str(saved.pk)
    assert ref["cause"] == lookup.NOISE_WORD
    assert ref["clickable"] is True
    # No series and no change events were read for it.
    assert timed == []


def _run(metric, window, direction, *, compare=None):
    """A saved run that found the number moving ``direction``."""
    saved = _noise(metric, window)
    saved.request["compare"] = compare
    onset = {"t": window["start"].isoformat(), "direction": direction, "delta": 1.0}
    saved.result = {"family": None, "change": {"onset": onset}}
    return saved


def test_a_move_is_answered_only_by_a_run_that_found_that_move(
    monkeypatch, timed, window
):
    """The page says a number is up: a run that found it holding, one that
    explains a fall and one that sets two groups against each other are no
    answer, so what the page offers never opens "Not a real change"."""
    metric = {"type": "topic_measure", "id": "resolution_rate"}
    monkeypatch.setattr(lookup, "_topics", lambda *_: {})
    held, fall = _noise(metric, window), _run(metric, window, "down")
    groups = _run(metric, window, "up", compare={"mode": lookup.groups.GROUPS})
    rise = _run(metric, window, "up")
    query = {"key": "n", "metric": metric, **window, "moved": "up"}

    def answer(saved, **asked):
        monkeypatch.setattr(lookup, "_saved", lambda *_: saved)
        project = SimpleNamespace(pk=uuid4())
        return lookup.lookup(project, [{**query, **asked}])["n"]

    assert answer([held, fall, groups])["explanation_id"] is None
    assert timed == ["n"]
    assert answer([held, fall, groups, rise])["explanation_id"] == str(rise.pk)
    assert answer([fall, rise], moved="down")["explanation_id"] == str(fall.pk)
    # Asked without a direction, the newest answers as before.
    assert answer([held, rise], moved=None)["explanation_id"] == str(held.pk)


def test_a_number_that_held_opens_no_run_that_found_it_moving(
    monkeypatch, timed, window
):
    """The page calls the change none: a run over other days that found a fall
    would open "Why did it drop?" from it. A comparison of two groups makes no
    such claim, and still answers Why different?."""
    metric = {"type": "topic_measure", "id": "resolution_rate"}
    monkeypatch.setattr(lookup, "_topics", lambda *_: {})
    fall, held = _run(metric, window, "down"), _noise(metric, window)
    groups = _run(metric, window, "down", compare={"mode": lookup.groups.GROUPS})
    query = {"key": "n", "metric": metric, **window, "saved_only": True}

    def answer(*saved):
        monkeypatch.setattr(lookup, "_saved", lambda *_: list(saved))
        return lookup.lookup(SimpleNamespace(pk=uuid4()), [query])["n"]

    assert answer(fall)["explanation_id"] is None
    assert answer(fall)["clickable"] is False
    assert answer(fall, held)["explanation_id"] == str(held.pk)
    assert answer(fall, groups)["explanation_id"] == str(groups.pk)
    assert timed == []


def test_a_move_starts_the_question_the_page_asks(now):
    """This week against the one before it, across the day they meet."""
    start, against = now - timedelta(days=7), now - timedelta(days=14)
    raw = {
        "key": "n",
        "metric": {"type": "topic_measure", "id": "resolution_rate"},
        "start": start,
        "end": now,
        "moved": "up",
        "against": against.isoformat(),
    }
    project = SimpleNamespace(pk=uuid4())

    def body(**asked):
        query = lookup._query({**raw, **asked})
        return lookup._create(project, query, lookup._plan(query), {})

    asked = body()
    assert (asked["start"], asked["split_at"], asked["end"]) == (
        against.isoformat(),
        start.isoformat(),
        now.isoformat(),
    )
    assert asked["bucket"] == "day" and "compare" not in asked
    # Nothing before it, or more days than one question reads: what moved the
    # number inside the window.
    for before in (None, now - timedelta(days=61)):
        assert "split_at" not in body(against=before)
    assert "before_end" not in asked
    # A day against the same day last week, as its page asks it: by the hour,
    # with the days between in neither.
    day = {
        "start": now - timedelta(days=1),
        "against": now - timedelta(days=8),
        "against_end": now - timedelta(days=7),
    }
    asked = body(**day)
    assert (asked["start"], asked["before_end"], asked["split_at"]) == (
        day["against"].isoformat(),
        day["against_end"].isoformat(),
        day["start"].isoformat(),
    )
    assert asked["bucket"] == "hour"
    keys = {
        lookup._cache_key(project, lookup._query({**raw, **day, "against_end": end}))
        for end in (day["against_end"], None)
    }
    assert len(keys) == 2


def test_a_change_too_small_to_tell_is_not_called_ups_and_downs(window):
    result = {
        "family": None,
        "verdict": {"kind": explain.NOISE, "headline": explain.TOO_FEW_TO_TELL},
    }
    assert lookup.cause_word(result) == "Too few to tell"


def test_why_refs_says_which_way_a_row_moved_and_from_which_days(monkeypatch, now):
    asked = {}

    def fake_lookup(_project, queries):
        asked.update({query["key"]: query for query in queries})
        return {}

    monkeypatch.setattr(lookup, "lookup", fake_lookup)
    rows = [
        {"id": "up", "measure": {"significant": True, "delta": 0.22}},
        {"id": "down", "measure": {"significant": True, "delta": -0.1}},
        {"id": "held", "measure": {"significant": False, "delta": 0.01}},
    ]
    week, day = ((now - timedelta(days=days), now) for days in (7, 1))
    for window, compare, before in (
        (week, "prev7", (now - timedelta(days=14)).isoformat()),
        (week, "release:x", None),
        # Today against the same day last week, with days between that the page
        # does not compare; against the 30 days up to today, with none.
        (day, "prev7", (now - timedelta(days=8)).isoformat()),
        (day, "prev30", (now - timedelta(days=31)).isoformat()),
    ):
        asked.clear()
        analytics.why_refs(
            SimpleNamespace(pk=uuid4()),
            "want",
            rows,
            window,
            "resolution_rate",
            compare,
        )
        assert asked["up"]["moved"] == "up" and asked["down"]["moved"] == "down"
        assert asked["up"]["against"] == before
        ends = asked["up"].get("against_end")
        same_day = window is day and compare == "prev7"
        assert ends == ((now - timedelta(days=7)).isoformat() if same_day else None)
        assert "moved" not in asked["held"]


def test_a_saved_only_miss_reads_no_series_and_never_hides_the_timed_answer(
    monkeypatch, timed, kept, window
):
    metric = {"type": "system_metric", "id": "error_rate"}
    monkeypatch.setattr(lookup, "_saved", lambda *_: [])
    project = SimpleNamespace(pk=uuid4())
    held = {"key": "held", "metric": metric, **window, "saved_only": True}
    ref = lookup.lookup(project, [held])["held"]
    assert ref["clickable"] is False and ref["explanation_id"] is None
    assert timed == []
    # The same number asked in full (it moved) still reads its timing: the
    # saved-only miss is kept apart from it.
    moved = {"key": "moved", "metric": metric, **window}
    ref = lookup.lookup(project, [moved])["moved"]
    assert ref["clickable"] is True and ref["fits"] == 1
    assert timed == ["moved"]
    # Asked again, each reads its own kept answer, in one cache read.
    trips = kept.trips
    again = lookup.lookup(project, [held, moved])
    assert again["held"]["clickable"] is False
    assert again["moved"]["clickable"] is True
    assert timed == ["moved"]
    assert kept.trips == trips + 1


TOPIC_MEASURE = {"type": "topic_measure", "id": "resolution_rate"}


@pytest.fixture
def topic(monkeypatch):
    """One live topic of the project, with no lens."""
    topic_id = str(uuid4())
    monkeypatch.setattr(
        lookup,
        "_topics",
        lambda _project, ids: {
            i: SimpleNamespace(pk=topic_id, lens=None) for i in ids if i == topic_id
        },
    )
    return topic_id


def _topic_run(topic_id, window, result, **asked):
    return WhyExplanation(
        id=uuid4(),
        status=COMPLETED,
        request={
            "metric": {**TOPIC_MEASURE, "topic_id": topic_id},
            "window": {k: v.isoformat() for k, v in window.items()},
            "scope": {"topic_id": topic_id},
            **asked,
        },
        result=result,
    )


def _groups_run(topic_id, window, result):
    return _topic_run(
        topic_id,
        window,
        result,
        compare={"mode": "groups"},
        split={"key": "attr:plan", "a": "free", "b": "pro"},
    )


def _topic_query(key, topic_id, window, **extra):
    return {
        "key": key,
        "metric": TOPIC_MEASURE,
        "topic_id": topic_id,
        **window,
        **extra,
    }


def test_a_group_comparison_does_not_answer_a_topic_lookup(
    monkeypatch, timed, topic, window
):
    no_gap = _groups_run(
        topic,
        window,
        {
            "family": explain.NOISE,
            "verdict": {"kind": explain.NOISE, "headline": "No real gap"},
        },
    )
    monkeypatch.setattr(lookup, "_saved", lambda *_: [no_gap])
    query = _topic_query("t", topic, window)
    ref = lookup.lookup(SimpleNamespace(pk=uuid4()), [query])["t"]
    assert ref["explanation_id"] != str(no_gap.pk)
    assert ref["cause"] != lookup.NOISE_WORD
    # The topic's move is answered by its timing instead.
    assert ref["fits"] == 1 and ref["confidence"] == explain.TIMING_ONLY
    assert timed == ["t"]


def test_a_likely_group_comparison_does_not_outrank_a_timed_explanation(
    monkeypatch, timed, topic, window
):
    gap = _groups_run(
        topic,
        window,
        {
            "confidence": explain.LIKELY,
            "verdict": {
                "kind": explain.CAUSE,
                "headline": "free on Prompt v2 · 3 of 5 points",
            },
            "change": {"onset": {"t": window["start"].isoformat()}},
        },
    )
    timing = _topic_run(
        topic,
        window,
        {"confidence": explain.TIMING_ONLY, "verdict": {"kind": explain.CAUSE}},
    )
    # Newest first, as the saved explanations are read.
    monkeypatch.setattr(lookup, "_saved", lambda *_: [gap, timing])
    query = _topic_query("t", topic, window)
    ref = lookup.lookup(SimpleNamespace(pk=uuid4()), [query])["t"]
    assert ref["explanation_id"] == str(timing.pk)
    assert timed == []


def test_a_saved_only_topic_lookup_skips_a_group_comparison(
    monkeypatch, timed, topic, window
):
    gap = _groups_run(
        topic,
        window,
        {
            "confidence": explain.LIKELY,
            "verdict": {"kind": explain.CAUSE, "headline": "free on Prompt v2"},
        },
    )
    monkeypatch.setattr(lookup, "_saved", lambda *_: [gap])
    query = _topic_query("t", topic, window, saved_only=True)
    ref = lookup.lookup(SimpleNamespace(pk=uuid4()), [query])["t"]
    assert ref["clickable"] is False and ref["explanation_id"] is None
    assert timed == []


@pytest.mark.parametrize(
    "metric, scale",
    [
        ({"type": "topic_measure", "id": "resolution_rate"}, 0.01),
        ({"type": "system_metric", "id": "error_rate"}, 1),
        ({"type": "eval_metric", "id": str(uuid4())}, 1),
    ],
)
def test_a_rate_has_no_move_to_time_in_days_of_a_few_readings(now, metric, scale):
    """A link to a number's changes finds a move by the rule its explanation
    reads it by: forty sessions a day of which an eval scored one, or a
    topic's three quiet days, are no change. The same days with forty readings
    are."""
    query = {"metric": metric, "start": now - timedelta(days=14), "end": now}
    plan = {"bucket": "day", "end": now}

    def onset(readings):
        levels = [90, 91, 89, 90, 92, 88, 90, 91, 89, 90, 91]
        days = [(level, 40) for level in levels] + [(100, readings)] * 3
        points = [
            {"t": now - timedelta(days=14 - i), "value": value * scale, "n": n}
            for i, (value, n) in enumerate(days)
        ]
        return lookup._onset(points, query, plan)

    assert onset(1) is None
    assert onset(40)["t"] == now - timedelta(days=3)


@pytest.mark.parametrize(
    "metric, scale, moves",
    [
        ({"type": "topic_measure", "id": "resolution_rate"}, 0.01, False),
        ({"type": "system_metric", "id": "error_rate"}, 1, True),
        ({"type": "eval_metric", "id": str(uuid4())}, 1, True),
    ],
)
def test_twelve_days_of_one_reading_time_a_move_as_their_explanation_does(
    now, metric, scale, moves
):
    """Six days at 100%, then six at 0%, one reading each: a project's own
    rate moved there, and a topic's has too few sessions, as its list says.
    Four of six against two of six is no move of either."""
    query = {"metric": metric, "start": now - timedelta(days=12), "end": now}
    plan = {"bucket": "day", "end": now}

    def onset(*levels):
        points = [
            {"t": now - timedelta(days=12 - i), "value": level * scale, "n": 1}
            for i, level in enumerate(levels)
        ]
        return lookup._onset(points, query, plan)

    found = onset(*[100] * 6, *[0] * 6)
    if moves:
        assert (found["t"], found["direction"]) == (now - timedelta(days=6), "down")
    else:
        assert found is None
    assert onset(100, 0, 100, 100, 0, 100, 0, 100, 0, 0, 100, 0) is None


def test_a_topics_days_say_how_many_readings_they_hold(monkeypatch, now):
    rows = [{"date": "2026-12-20", "sessions": 40, "readings": 2, "measure": 0.5}]
    monkeypatch.setattr(analytics, "daily", lambda *_, **__: {"t1": rows})
    plan = {"start": now - timedelta(days=14), "end": now}
    [point] = lookup._daily(None, "want", ["t1"], plan, "eval:x")["t1"]
    assert (point["value"], point["n"]) == (0.5, 2)


def test_why_refs_looks_up_moved_rows_in_full_then_held_rows_saved_only(
    monkeypatch, now
):
    asked = []

    def fake_lookup(_project, queries):
        asked.extend(queries)
        return {query["key"]: {"clickable": True} for query in queries}

    monkeypatch.setattr(lookup, "lookup", fake_lookup)
    rows = [
        {"id": "a", "measure": {"significant": False, "value": 0.8}},
        {"id": "b", "measure": {"significant": True, "value": 0.6}},
        # No reading: nothing to explain.
        {"id": "c", "measure": None},
        {"id": "d", "measure": {"significant": False, "value": 0.7}},
    ]
    window = (now - timedelta(days=7), now)
    refs = analytics.why_refs(
        SimpleNamespace(pk=uuid4()), "want", rows, window, "resolution_rate"
    )
    assert [query["key"] for query in asked] == ["b", "a", "d"]
    assert [query.get("saved_only", False) for query in asked] == [False, True, True]
    assert set(refs) == {"a", "b", "d"}


def test_why_refs_asks_about_a_large_change_nothing_tests(monkeypatch, now):
    """No change of a cost is called one, and a large one on enough sessions
    is still asked about; a rate that held is not, whatever it did."""
    asked = []

    def fake_lookup(_project, queries):
        asked.extend(queries)
        return {}

    monkeypatch.setattr(lookup, "lookup", fake_lookup)

    def row(key, value, *, sessions=40, q=None):
        measure = {"value": value, "previous": 0.1, "delta": value - 0.1, "q": q}
        measure["significant"] = False
        return {"id": key, "sessions": sessions, "measure": measure}

    analytics.why_refs(
        SimpleNamespace(pk=uuid4()),
        "want",
        [
            row("small", 0.105),
            row("large", 0.15),
            row("few", 0.15, sessions=29),
            row("rate", 0.15, q=0.4),
        ],
        (now - timedelta(days=7), now),
        "cost_per_session",
        "prev7",
    )
    assert [query["key"] for query in asked] == ["large", "small", "few", "rate"]
    assert asked[0]["moved"] == "up"
    assert all(query["saved_only"] for query in asked[1:])


def test_why_refs_keeps_the_moved_rows_within_the_cap(monkeypatch, now):
    asked = []

    def fake_lookup(_project, queries):
        asked.extend(queries)
        return {}

    monkeypatch.setattr(lookup, "lookup", fake_lookup)
    monkeypatch.setattr(analytics, "MAX_WHY_QUERIES", 2)
    rows = [
        {"id": "held", "measure": {"significant": False, "value": 0.8}},
        {"id": "m1", "measure": {"significant": True, "value": 0.6}},
        {"id": "m2", "measure": {"significant": True, "value": 0.5}},
    ]
    analytics.why_refs(
        SimpleNamespace(pk=uuid4()),
        "want",
        rows,
        (now - timedelta(days=7), now),
        "resolution_rate",
    )
    assert [query["key"] for query in asked] == ["m1", "m2"]


def _saved_with_confidence(metric, window, confidence, *, scope=None):
    return WhyExplanation(
        id=uuid4(),
        status=COMPLETED,
        request={
            "metric": metric,
            "window": {k: v.isoformat() for k, v in window.items()},
            "scope": scope or {},
        },
        result={
            "confidence": confidence,
            "verdict": {"kind": explain.CAUSE, "headline": "Prompt v2.4"},
        },
    )


def test_an_explanation_completed_after_a_cached_timing_answer_is_linked(
    monkeypatch, timed, window
):
    metric = {"type": "system_metric", "id": "latency_p95"}
    saved_rows = []
    monkeypatch.setattr(lookup, "_saved", lambda *_: list(saved_rows))
    project = SimpleNamespace(pk=uuid4())
    query = {"key": "k", "metric": metric, **window}

    first = lookup.lookup(project, [query])["k"]
    assert first["explanation_id"] is None
    assert first["clickable"] is True and first["fits"] == 1
    assert timed == ["k"]

    saved = _noise(metric, window)
    saved_rows.append(saved)
    lookup.saved_changed(project.pk)

    second = lookup.lookup(project, [query])["k"]
    assert second["explanation_id"] == str(saved.pk)
    assert second["clickable"] is True
    assert timed == ["k"]


def test_saved_only_miss_is_linked_after_explanation_completes(
    monkeypatch, timed, window
):
    metric = {"type": "system_metric", "id": "latency_p95"}
    saved_rows = []
    monkeypatch.setattr(lookup, "_saved", lambda *_: list(saved_rows))
    project = SimpleNamespace(pk=uuid4())
    query = {"key": "held", "metric": metric, **window, "saved_only": True}

    first = lookup.lookup(project, [query])["held"]
    assert first["clickable"] is False and first["explanation_id"] is None
    assert timed == []

    saved = _noise(metric, window)
    saved_rows.append(saved)
    lookup.saved_changed(project.pk)

    second = lookup.lookup(project, [query])["held"]
    assert second["clickable"] is True
    assert second["explanation_id"] == str(saved.pk)
    assert timed == []


def test_a_stronger_completed_explanation_replaces_a_cached_weaker_link(
    monkeypatch, timed, window
):
    metric = {"type": "system_metric", "id": "error_rate"}
    weak = _saved_with_confidence(metric, window, explain.TIMING_ONLY)
    strong = _saved_with_confidence(metric, window, explain.LIKELY)
    saved_rows = [weak]
    monkeypatch.setattr(lookup, "_saved", lambda *_: list(saved_rows))
    project = SimpleNamespace(pk=uuid4())
    query = {"key": "k", "metric": metric, **window}

    first = lookup.lookup(project, [query])["k"]
    assert first["explanation_id"] == str(weak.pk)
    assert first["confidence"] == explain.TIMING_ONLY

    saved_rows.insert(0, strong)
    lookup.saved_changed(project.pk)

    second = lookup.lookup(project, [query])["k"]
    assert second["explanation_id"] == str(strong.pk)
    assert second["confidence"] == explain.LIKELY
    assert timed == []


def test_a_warm_lookup_reads_no_saved_explanations(monkeypatch, timed, kept, window):
    metric = {"type": "system_metric", "id": "latency_p95"}
    monkeypatch.setattr(lookup, "_saved", lambda *_: [])
    project = SimpleNamespace(pk=uuid4())
    query = {"key": "k", "metric": metric, **window}

    first = lookup.lookup(project, [query])["k"]
    trips = kept.trips

    def fail(*_args, **_kwargs):
        raise AssertionError("warm cache hit must not read Postgres")

    monkeypatch.setattr(lookup, "_saved", fail)
    monkeypatch.setattr(lookup, "_topics", fail)

    second = lookup.lookup(project, [query])["k"]
    assert second == first
    assert kept.trips == trips + 1


def test_topic_scoped_cached_lookup_links_newly_completed_explanation(
    monkeypatch, timed, window
):
    topic_id = str(uuid4())
    metric = {"type": "topic_measure", "id": "resolution_rate", "topic_id": topic_id}
    saved_rows = []
    monkeypatch.setattr(lookup, "_saved", lambda *_: list(saved_rows))
    monkeypatch.setattr(
        lookup,
        "_topics",
        lambda *_a: {topic_id: SimpleNamespace(pk=topic_id, lens="want")},
    )
    project = SimpleNamespace(pk=uuid4())
    query = {
        "key": "t1",
        "metric": {"type": "topic_measure", "id": "resolution_rate"},
        "topic_id": topic_id,
        "lens": "want",
        **window,
    }

    first = lookup.lookup(project, [query])["t1"]
    assert first["explanation_id"] is None

    saved = _saved_with_confidence(
        metric, window, explain.LIKELY, scope={"topic_id": topic_id}
    )
    saved_rows.append(saved)
    lookup.saved_changed(project.pk)

    second = lookup.lookup(project, [query])["t1"]
    assert second["explanation_id"] == str(saved.pk)
    assert second["clickable"] is True


@pytest.mark.parametrize("case", ["unknown_topic", "mismatched_lens"])
def test_unknown_topic_or_mismatched_lens_stays_not_clickable_after_bump(
    monkeypatch, timed, window, case
):
    topic_id = str(uuid4())
    metric = {"type": "topic_measure", "id": "resolution_rate", "topic_id": topic_id}
    saved_rows = []
    topics = (
        {}
        if case == "unknown_topic"
        else {topic_id: SimpleNamespace(pk=topic_id, lens="other_lens")}
    )
    monkeypatch.setattr(lookup, "_saved", lambda *_: list(saved_rows))
    monkeypatch.setattr(lookup, "_topics", lambda *_a: topics)
    project = SimpleNamespace(pk=uuid4())
    query = {
        "key": "t1",
        "metric": {"type": "topic_measure", "id": "resolution_rate"},
        "topic_id": topic_id,
        "lens": "want",
        **window,
    }

    first = lookup.lookup(project, [query])["t1"]
    assert first["clickable"] is False
    assert timed == []

    saved_rows.append(
        _saved_with_confidence(
            metric, window, explain.LIKELY, scope={"topic_id": topic_id}
        )
    )
    lookup.saved_changed(project.pk)

    second = lookup.lookup(project, [query])["t1"]
    assert second["clickable"] is False
    assert second["explanation_id"] is None
    assert timed == []
