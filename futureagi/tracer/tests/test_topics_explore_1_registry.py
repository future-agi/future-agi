"""The Explore registry (tracer.services.topics.explore.run): it imports a
view's module lazily, wraps what the view returns in the common envelope,
answers "could not be drawn" when a view is missing or fails, drops topics a
filter emptied, and adds the "still sorting" footnote.

View modules are faked through sys.modules, so these tests do not depend on
the views explore-2 and explore-3 build.
"""

from __future__ import annotations

import math
import sys
import time
import types
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone

from tracer.models.topics import (
    TopicStatus,
    TopicTaxonomySource,
    TopicTaxonomyVersion,
)
from tracer.services.topics import explore, freshness
from tracer.services.topics.scope import UnitIds
from tracer.tests._topics import topic

pytestmark = pytest.mark.django_db

END = datetime(2026, 12, 9, tzinfo=UTC)
WINDOW = (END - timedelta(days=7), END)


def fake_view(monkeypatch, view, result=None, *, raises=None):
    """Installs a stand-in for ``explore/<view>.py`` that records its calls."""
    module = types.ModuleType(f"tracer.services.topics.explore.{view}")
    module.calls = []

    def compute(project, **kwargs):
        module.calls.append({"project": project, **kwargs})
        if raises is not None:
            raise raises
        return result if result is not None else {}

    module.compute = compute
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def run(project, view="moved", *, lens="want", measure="resolution_rate", **kw):
    options = {
        "lens": lens,
        "window": WINDOW,
        "compare": "prev7",
        "measure_id": measure,
        "unit_ids": None,
        "topic_id": None,
        "params": {},
        "source": "live",
    }
    options.update(kw)
    return explore.run(view, project, **options)


class Recorder:
    def __init__(self):
        self.calls = []

    def _record(self, level):
        def record(event, **fields):
            self.calls.append((level, event, fields))

        return record

    def __getattr__(self, level):
        return self._record(level)


@pytest.mark.parametrize(
    "short,age,units_age,kept_for",
    [
        (False, 0, 0, explore.RESULT_TTL_S),
        # Drawn from numbers read a while ago, or of units its filters kept
        # then: for what is left of them, all of it, as no last build follows.
        (False, 600, 0, 300),
        (False, 0, 400, 500),
        # Short of a part: read again soon, as a shared read is.
        (True, 0, 0, freshness.DEGRADED_CACHE_S),
        (True, 600, 0, freshness.DEGRADED_CACHE_S),
        # Nothing is left of it: not kept.
        (False, 1200, 0, None),
    ],
)
def test_explores_copy_lives_as_the_numbers_in_it_and_as_whole_as_they_are(
    monkeypatch, observe_project, short, age, units_age, kept_for
):
    module = fake_view(monkeypatch, "moved")
    now = time.time()

    def compute(project, **kwargs):
        freshness.note(now - age)
        if short:
            freshness.mark_degraded("part")
        return {"items": [{"kind": "topic"}]}

    module.compute = compute
    kept = []
    monkeypatch.setattr(cache, "set", lambda *entry: kept.append(entry))
    unit_ids = None
    if units_age:
        unit_ids = UnitIds({"s1"})
        unit_ids.read_at = now - units_age
    found = run(observe_project, "moved", keep_as="a-card", unit_ids=unit_ids)
    assert found["state"] == "ok"
    if kept_for is None:
        assert kept == []
        return
    [(key, copy, ttl)] = kept
    assert (key, ttl) == ("a-card", pytest.approx(kept_for, abs=2))
    # It says when the oldest of it was read, and that it is short of a part.
    assert copy["at"] == pytest.approx(now - max(age, units_age), abs=2)
    assert copy["answer"] == found and ("degraded" in copy) is short


def test_views_are_exactly_the_contract_tuple():
    assert explore.VIEWS == (
        "moved",
        "fixfirst",
        "hurt",
        "trends",
        "silent",
        "evals",
        "spend",
    )
    assert set(explore.VIEW_TITLES) == set(explore.VIEWS)


def test_a_partial_result_gets_the_title_and_scope_tag(monkeypatch, observe_project):
    moved = fake_view(monkeypatch, "moved", {"items": [{"kind": "topic"}]})

    result = run(observe_project, "moved")

    assert result == {
        "view": "moved",
        "lens": "want",
        "title": "What moved this week",
        "scope_tag": "What users want · Resolution rate",
        "answer": None,
        "state": "ok",
        "note": None,
        "sorting_note": None,
        "items": [{"kind": "topic"}],
        "extra": {},
    }
    (call,) = moved.calls
    assert call["project"] == observe_project
    assert call["lens"] == "want"
    assert call["window"] == WINDOW
    assert call["measure_id"] == "resolution_rate"
    assert call["source"] == "live"


def test_the_scope_tag_follows_the_rows_lens_and_the_measure(
    monkeypatch, observe_project
):
    fake_view(monkeypatch, "moved")
    fake_view(monkeypatch, "trends")

    short = run(observe_project, "moved", lens="short", measure="ended_badly")
    assert short["scope_tag"] == "Where AI falls short · Ended badly"
    # A view that ignores the measure names only the rows' grouping.
    trends = run(observe_project, "trends", lens="feel")
    assert trends["scope_tag"] == "What users want"
    # Without the measure catalog, an attribute measure is named by its key.
    import tracer.services.topics as topics_package

    monkeypatch.delattr(topics_package, "measures", raising=False)
    monkeypatch.setitem(sys.modules, "tracer.services.topics.measures", None)
    attr = run(observe_project, "moved", measure="attr:plan_tier")
    assert attr["scope_tag"] == "What users want · plan_tier"


def test_the_view_keeps_its_own_title_and_scope_tag(monkeypatch, observe_project):
    fake_view(monkeypatch, "spend", {"title": "Where call time goes", "scope_tag": ""})
    result = run(observe_project, "spend")
    assert result["title"] == "Where call time goes"
    # An empty scope tag falls back to the envelope's.
    assert result["scope_tag"] == "What users want"


def test_the_answer_is_normalised(monkeypatch, observe_project):
    fake_view(
        monkeypatch,
        "fixfirst",
        {
            "answer": {"text": "x" * 300, "value": math.nan, "tone": "awful"},
            "items": [{"lost": math.inf, "chips": [1.5, -math.inf]}, "not a row"],
            "extra": {"total_lost": math.nan, "nested": {"share": math.nan}},
        },
    )

    result = run(observe_project, "fixfirst")

    assert result["answer"] == {"text": "x" * 200, "value": None, "tone": "neutral"}
    assert result["items"] == [{"lost": None, "chips": [1.5, None]}]
    assert result["extra"] == {"total_lost": None, "nested": {"share": None}}


def test_a_text_answer_and_a_good_tone_are_kept(monkeypatch, observe_project):
    fake_view(monkeypatch, "evals", {"answer": "Tone v4 · 3 topics"})
    assert run(observe_project, "evals")["answer"] == {
        "text": "Tone v4 · 3 topics",
        "value": None,
        "tone": "neutral",
    }
    good = {"answer": {"text": "Up", "value": 2, "tone": "good"}}
    fake_view(monkeypatch, "evals", good)
    assert run(observe_project, "evals")["answer"] == {
        "text": "Up",
        "value": 2.0,
        "tone": "good",
    }


def test_an_unknown_state_reads_as_ok(monkeypatch, observe_project):
    fake_view(monkeypatch, "trends", {"state": "exploded", "note": 12})
    result = run(observe_project, "trends")
    assert result["state"] == "ok"
    assert result["note"] is None
    fake_view(monkeypatch, "trends", {"state": "weak", "note": "No group stands out."})
    weak = run(observe_project, "trends")
    assert (weak["state"], weak["note"]) == ("weak", "No group stands out.")


def test_a_missing_view_module_cannot_draw(monkeypatch, observe_project):
    recorder = Recorder()
    monkeypatch.setattr(explore, "logger", recorder)
    monkeypatch.setitem(sys.modules, "tracer.services.topics.explore.silent", None)

    result = run(observe_project, "silent")

    assert result["state"] == "cannot_draw"
    assert result["title"] == "Struggles with few errors"
    assert result["items"] == []
    assert ("warning", "topics_explore_view_missing", {"view": "silent"}) in (
        recorder.calls
    )


def test_a_view_that_raises_cannot_draw_and_is_logged(monkeypatch, observe_project):
    recorder = Recorder()
    monkeypatch.setattr(explore, "logger", recorder)
    fake_view(monkeypatch, "spend", raises=ZeroDivisionError("no sessions"))

    result = run(observe_project, "spend")

    assert result["state"] == "cannot_draw"
    assert result["answer"] is None
    assert (
        "exception",
        "topics_explore_view_failed",
        {"view": "spend", "project_id": str(observe_project.id)},
    ) in recorder.calls


def test_filtered_items_without_sessions_drop_out(monkeypatch, observe_project):
    rows = [
        {"topic_id": "a", "sessions": 12},
        {"topic_id": "b", "sessions": 0},
        {"topic_id": "c", "sessions": 0.0},
        {"topic_id": "d"},
    ]
    fake_view(monkeypatch, "silent", {"items": rows})

    unfiltered = run(observe_project, "silent")
    filtered = run(observe_project, "silent", unit_ids={"u1", "u2"})

    assert [item["topic_id"] for item in unfiltered["items"]] == ["a", "b", "c", "d"]
    assert [item["topic_id"] for item in filtered["items"]] == ["a", "d"]


@pytest.mark.parametrize("view", explore.VIEWS)
def test_filters_that_keep_nothing_say_so_without_reading(
    monkeypatch, observe_project, view
):
    # A filter no unit matches (an attribute nothing carries) is an empty
    # filter, not a card that could not be drawn.
    module = fake_view(monkeypatch, view, raises=AssertionError("read"))

    result = run(observe_project, view, unit_ids=set(), params={"unit": "sessions"})

    assert module.calls == []
    assert result["state"] == "ok"
    assert result["items"] == []
    assert result["answer"] is None
    assert result["note"] == "No sessions match these filters"
    assert result["title"] == explore.VIEW_TITLES[view]


def test_an_empty_filter_names_the_projects_units(observe_project):
    voice = types.SimpleNamespace(source="simulator")
    calls = explore.no_match_note(voice, {"unit": "sessions"})
    runs = explore.no_match_note(observe_project, {"unit": "traces"})
    sessions = explore.no_match_note(observe_project, None)
    assert calls == "No calls match these filters"
    assert runs == "No runs match these filters"
    assert sessions == "No sessions match these filters"


def test_a_custom_lens_without_a_version_is_sorting(monkeypatch, observe_project):
    trends = fake_view(monkeypatch, "trends")

    result = run(observe_project, "trends", lens="refund-reason")

    assert result["state"] == "sorting"
    assert trends.calls == []
    TopicTaxonomyVersion.objects.create(
        project=observe_project,
        lens="refund-reason",
        version=1,
        source=TopicTaxonomySource.SETUP,
        frozen_at=timezone.now(),
    )
    assert run(observe_project, "trends", lens="refund-reason")["state"] == "ok"


def test_the_bridge_draws_only_what_a_sample_can(monkeypatch, observe_project):
    hurt = fake_view(monkeypatch, "hurt")
    moved = fake_view(monkeypatch, "moved")
    trends = fake_view(monkeypatch, "trends", {"items": [{"topic_id": "a"}]})
    bridge = {"source": "insights_report", "params": {"run_id": "r1"}}

    assert run(observe_project, "hurt", **bridge)["state"] == "bridge_unavailable"
    blocked = run(observe_project, "moved", **bridge)
    assert blocked["state"] == "cannot_draw"
    assert blocked["note"] == "A report sample has no earlier week to compare."
    drawn = run(observe_project, "trends", **bridge)
    assert drawn["state"] == "ok"
    assert drawn["items"] == [{"topic_id": "a"}]
    assert hurt.calls == []
    assert moved.calls == []
    assert trends.calls[0]["params"] == {"run_id": "r1"}
    # A report sample sorts nothing, so it has no footnote.
    assert drawn["sorting_note"] is None


def _sorting(project, name, **progress):
    return topic(project, name, sort_progress=progress)


def test_the_footnote_counts_topics_still_sorting(monkeypatch, observe_project):
    fake_view(monkeypatch, "trends")
    _sorting(observe_project, "Refunds", done=10, total=100)
    _sorting(observe_project, "Gift cards", done=10, total=100)
    _sorting(observe_project, "Finished", done=100, total=100)
    _sorting(observe_project, "Stamped", done=40, total=100, finished_at="2026-12-08")
    topic(
        observe_project,
        "Hidden",
        status=TopicStatus.HIDDEN,
        sort_progress={"done": 1, "total": 9},
    )
    topic(observe_project, "Elsewhere", lens="short", sort_progress={"total": 9})
    topic(observe_project, "Plain")

    result = run(observe_project, "trends")

    assert result["sorting_note"] == "2 topics still sorting are not counted yet"


def test_one_topic_still_sorting_reads_in_the_singular(monkeypatch, observe_project):
    fake_view(monkeypatch, "trends")
    _sorting(observe_project, "Refunds", done=0, total=50)
    assert (
        run(observe_project, "trends")["sorting_note"]
        == "1 topic still sorting is not counted yet"
    )


def test_a_views_own_footnote_wins(monkeypatch, observe_project):
    fake_view(monkeypatch, "trends", {"sorting_note": "3 topics still sorting"})
    _sorting(observe_project, "Refunds", done=0, total=50)
    assert run(observe_project, "trends")["sorting_note"] == "3 topics still sorting"


def test_an_unknown_view_is_refused(observe_project):
    with pytest.raises(ValueError):
        run(observe_project, "everything")
