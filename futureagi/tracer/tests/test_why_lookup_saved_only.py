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
        return [(dict(ref), ["event"]) for _ in queries]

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
