"""A topic's two-attribute grid: POST /tracer/topics/grid/ (E20, F091).

Pure: the buckets of one axis and the one-line answer. Service: the grid
with the store, split and measure modules replaced by fakes. View: gates,
roles, scoping, validation and the 5-minute cache, with the grid service
replaced so the view tests need only a topic and its settings.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.conf import settings as django_settings
from django.core.cache import cache
from django.urls import path
from rest_framework import status

from tracer.services.topics import grid as grid_service
from tracer.services.topics import store
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics.grid import TopicGridView

GRID = "/tracer/topics/grid/"

# The route on its own, ahead of the app's routes (sign-in included), so
# these tests don't wait for it to be wired into tracer/urls.py.
urlpatterns = [
    path(GRID.lstrip("/"), TopicGridView.as_view()),
    *import_module(django_settings.ROOT_URLCONF).urlpatterns,
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

WINDOW = (datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 8, tzinfo=UTC))
REPO = {"key": "repo", "type": "attribute", "value_type": "string", "label": "Repo"}
AGENT = {"key": "agent", "type": "attribute", "value_type": "string", "label": "Agent"}


# ── Fakes ───────────────────────────────────────────────────────────────────
class FakeFacts:
    """The slice of a fact queryset the grid uses."""

    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, unit_id__in):
        keep = set(unit_id__in)
        return FakeFacts(r for r in self.rows if r["unit_id"] in keep)

    def order_by(self, *_fields):
        return FakeFacts(sorted(self.rows, key=lambda r: r["started_at"], reverse=True))

    def values_list(self, field, flat=True):
        return [r[field] for r in self.rows]

    def values(self, *_fields):
        return list(self.rows)


class FakeStore:
    def __init__(self, topic_ids, facts, truncated=False):
        self.topic_ids = list(topic_ids)
        self.rows = list(facts)
        self.truncated = truncated
        self.calls = []

    @staticmethod
    def canonical_unit_id(unit_id):
        return str(unit_id)

    def unit_ids_for_topic(self, project, lens, topic_id, *, window, limit=10000):
        self.calls.append(("unit_ids_for_topic", lens, topic_id, window, limit))
        return list(self.topic_ids), self.truncated

    def facts(self, project, *, unit=None, window=None, unit_ids=None):
        self.calls.append(("facts", unit, unit_ids))
        rows = self.rows
        if unit_ids is not None:
            rows = [r for r in rows if r["unit_id"] in unit_ids]
        return FakeFacts(rows)


def fake_split(attrs, calls=None):
    def unit_values(project, unit, unit_ids, key):
        if calls is not None:
            calls.append((unit, list(unit_ids), key))
        return {uid: (attrs.get(uid) or {}).get(key) for uid in unit_ids}

    return SimpleNamespace(unit_values=unit_values, SYSTEM_LABELS={})


def fake_measures(unit="pct", hib=True, describe_unit=None):
    """``describe_unit``: the project catalog's unit (default ``unit``)."""

    def reading_python(measure_id, rows):
        # A row whose ``ok`` is None has no reading of the measure.
        read = [r["ok"] for r in rows if r["ok"] is not None]
        return (sum(read) / len(read) if read else None), len(read)

    return SimpleNamespace(
        reading_python=reading_python,
        reduce_python=lambda measure_id, rows: reading_python(measure_id, rows)[0],
        parse_id=lambda measure_id: measure_id,
        EVAL_PREFIX="eval:",
        ATTR_PREFIX="attr:",
        unit_of=lambda measure_id: unit,
        higher_is_better=lambda measure_id: hib,
        describe=lambda project, measure_id, lens="want": {
            "id": measure_id,
            "label": measure_id,
            "unit": describe_unit or unit,
            "higher_is_better": hib,
        },
    )


def units(prefix, n, ok, **attrs):
    """n facts named prefix-0…, the first ``ok`` of them resolved."""
    start = datetime(2026, 12, 7, tzinfo=UTC)
    return [
        {
            "unit_id": f"{prefix}-{i}",
            "ok": i < ok,
            "started_at": start - timedelta(minutes=i),
            "attrs": dict(attrs),
        }
        for i in range(n)
    ]


def install(
    monkeypatch,
    topic_rows,
    population=None,
    *,
    truncated=False,
    unit="pct",
    describe_unit=None,
):
    rows = list(population if population is not None else topic_rows)
    fake = FakeStore([r["unit_id"] for r in topic_rows], rows, truncated=truncated)
    attrs = {r["unit_id"]: r["attrs"] for r in rows}
    split_calls = []
    monkeypatch.setattr(grid_service, "store", fake)
    monkeypatch.setattr(grid_service, "split", fake_split(attrs, split_calls))
    monkeypatch.setattr(
        grid_service,
        "measures",
        fake_measures(unit=unit, describe_unit=describe_unit),
    )
    return fake, split_calls


def run_grid(lens="want", unit_ids=None, x=REPO, y=AGENT):
    project = SimpleNamespace(id=uuid.uuid4(), source="")
    the_topic = SimpleNamespace(id=uuid.uuid4(), lens=lens)
    config = SimpleNamespace(unit="sessions")
    return grid_service.grid(
        project,
        the_topic,
        config=config,
        measure_id="resolution_rate",
        window=WINDOW,
        unit_ids=unit_ids,
        x=x,
        y=y,
    )


def cell(result, x, y):
    return next(c for c in result["cells"] if c["x"] == x and c["y"] == y)


# ── Pure: buckets ───────────────────────────────────────────────────────────
def test_text_buckets_keep_the_top_values_then_other_then_not_set():
    values = {}
    for i in range(12):
        for k in range(12 - i):
            values[f"u{i}-{k}"] = f"v{i}"
    values["n1"] = None
    values["n2"] = ""
    buckets, unit_to = grid_service.buckets_for(values)
    labels = [b["label"] for b in buckets]
    # 9 at most: 7 named, Other, Not set (Not set takes one place).
    assert labels == ["v0", "v1", "v2", "v3", "v4", "v5", "v6", "Other", "Not set"]
    other = buckets[7]
    assert other["is_other"] is True and other["v"] == "__other__"
    assert other["sessions"] == 5 + 4 + 3 + 2 + 1
    assert buckets[-1]["is_unset"] is True and buckets[-1]["sessions"] == 2
    assert unit_to["u11-0"] == "__other__"
    assert unit_to["u0-0"] == "v0"
    assert unit_to["n2"] == "__unset__"


def test_few_text_values_need_no_other():
    buckets, _ = grid_service.buckets_for({"a": "x", "b": "y", "c": "y", "d": 2.0})
    assert [b["label"] for b in buckets] == ["y", "2", "x"]
    assert not any(b["is_other"] or b["is_unset"] for b in buckets)


def test_numbers_split_at_quartiles_with_labels_and_cuts():
    values = {f"u{i}": float(i) for i in range(1, 9)}
    buckets, unit_to = grid_service.buckets_for(values)
    # Whole numbers are named by the ones a range holds.
    assert [b["label"] for b in buckets] == ["< 3", "3–4", "5–6", "≥ 7"]
    assert [b["sessions"] for b in buckets] == [2, 2, 2, 2]
    assert buckets[0]["cut"] == {"lo": None, "hi": 2.75}
    assert buckets[1]["cut"] == {"lo": 2.75, "hi": 4.5}
    assert buckets[-1]["cut"] == {"lo": 6.25, "hi": None}
    assert unit_to["u1"] == buckets[0]["v"] and unit_to["u8"] == buckets[-1]["v"]

    halves, _ = grid_service.buckets_for({f"u{i}": i / 2 for i in range(1, 9)})
    labels = [b["label"] for b in halves]
    assert labels == ["< 1.38", "1.38–2.25", "2.25–3.12", "≥ 3.12"]


def test_duplicate_quartile_cuts_collapse():
    values = {f"a{i}": 1 for i in range(10)}
    values.update({f"b{i}": v for i, v in enumerate([2, 3, 4, 5, 6])})
    buckets, _ = grid_service.buckets_for(values)
    labels = [b["label"] for b in buckets]
    assert len(labels) == len(set(labels))
    assert sum(b["sessions"] for b in buckets) == 15


def test_booleans_give_yes_and_no():
    buckets, unit_to = grid_service.buckets_for(
        {"a": True, "b": True, "c": True, "d": False, "e": False, "f": None}
    )
    assert [(b["label"], b["sessions"]) for b in buckets] == [
        ("Yes", 3),
        ("No", 2),
        ("Not set", 1),
    ]
    assert unit_to["a"] == "true" and unit_to["d"] == "false"


def test_a_real_not_set_value_keeps_its_label_and_the_unset_bucket_is_qualified():
    values = {f"r{i}": "Not set" for i in range(3)}
    values.update({"n1": None, "n2": "", "a": "A"})
    buckets, unit_to = grid_service.buckets_for(values)
    labels = [b["label"] for b in buckets]
    assert len(labels) == len(set(labels))
    real = next(b for b in buckets if b["v"] == "Not set")
    assert real["label"] == "Not set" and real["sessions"] == 3
    unset = buckets[-1]
    assert unset["v"] == "__unset__" and unset["is_unset"] is True
    assert unset["label"] == "Not set (no value)" and unset["sessions"] == 2
    assert unit_to["r0"] == "Not set" and unit_to["n1"] == "__unset__"


def test_a_real_other_value_keeps_its_label_and_the_overflow_is_qualified():
    values = {f"o{k}": "Other" for k in range(20)}
    for i in range(10):
        for k in range(12 - i):
            values[f"u{i}-{k}"] = f"v{i}"
    buckets, unit_to = grid_service.buckets_for(values)
    labels = [b["label"] for b in buckets]
    assert len(labels) == len(set(labels))
    assert labels[0] == "Other" and buckets[0]["v"] == "Other"
    assert buckets[0]["sessions"] == 20 and buckets[0]["is_other"] is False
    overflow = buckets[-1]
    assert overflow["v"] == "__other__" and overflow["is_other"] is True
    assert overflow["label"] == "Other (rest)"
    assert overflow["sessions"] == 5 + 4 + 3
    assert unit_to["o0"] == "Other" and unit_to["u9-0"] == "__other__"


def test_a_qualified_label_that_is_also_a_real_value_is_qualified_again():
    values = {"a": "Not set", "b": "Not set (no value)", "c": None}
    buckets, _ = grid_service.buckets_for(values)
    labels = [b["label"] for b in buckets]
    assert len(labels) == len(set(labels))
    assert {"Not set", "Not set (no value)"} <= set(labels)
    assert buckets[-1]["v"] == "__unset__"
    assert buckets[-1]["label"] not in {"Not set", "Not set (no value)"}


def test_value_keys_follow_the_axis_type():
    assert grid_service.value_key({"key": "plan", "type": "attribute"}) == "plan"
    assert grid_service.value_key({"key": "abc", "type": "eval"}) == "eval:abc"
    assert grid_service.value_key({"key": "eval:abc", "type": "eval"}) == "eval:abc"
    assert (
        grid_service.value_key({"key": "annotation.tone", "type": "annotation"})
        == "annotation:tone"
    )


def test_an_annotation_reads_its_label_first_then_its_key(monkeypatch):
    axis = {"key": "lbl-7", "type": "annotation", "label": "Tone"}
    assert grid_service.value_keys(axis) == ["annotation:Tone", "annotation:lbl-7"]
    assert grid_service.value_keys(
        {"key": "plan", "type": "attribute", "label": "Plan"}
    ) == ["plan"]
    calls = []
    stored = {
        "annotation:Tone": {"u1": "rude", "u2": None},
        "annotation:lbl-7": {"u2": "kind", "u3": None},
    }

    def unit_values(project, unit, unit_ids, key):
        calls.append((key, list(unit_ids)))
        return {uid: stored[key].get(uid) for uid in unit_ids}

    monkeypatch.setattr(grid_service, "split", SimpleNamespace(unit_values=unit_values))
    values = grid_service.axis_values(None, "sessions", ["u1", "u2", "u3"], axis)
    assert values == {"u1": "rude", "u2": "kind", "u3": None}
    # The key's column is read only for units the label left without a value.
    assert calls == [
        ("annotation:Tone", ["u1", "u2", "u3"]),
        ("annotation:lbl-7", ["u2", "u3"]),
    ]


# ── Pure: the answer ────────────────────────────────────────────────────────
def _c(x, y, value, n=60, ratio=None):
    return {"x": x, "y": y, "value": value, "sessions": n, "ratio": ratio}


def test_two_causes_when_the_cell_gap_dwarfs_the_margins():
    cells = [
        _c("Go", "1.8", 0.9),
        _c("Go", "1.9", 0.4),
        _c("Py", "1.8", 0.9),
        _c("Py", "1.9", 0.9),
    ]
    margins = {
        "x": [{"v": "Go", "value": 0.65}, {"v": "Py", "value": 0.9}],
        "y": [{"v": "1.8", "value": 0.9}, {"v": "1.9", "value": 0.65}],
    }
    answer = grid_service.answer_for(
        cells, margins, mode="measure", hib=True, rate=True, topic_value=0.775
    )
    assert answer == {
        "text": "Worst: Go × 1.9 · two causes together",
        "kind": "two_causes",
        "x": "Go",
        "y": "1.9",
    }


def test_one_cause_when_a_row_is_low_in_every_column():
    cells = [
        _c("A", "P", 0.5),
        _c("A", "Q", 0.5),
        _c("B", "P", 0.9),
        _c("B", "Q", 0.9),
        _c("C", "P", 0.9),
        _c("C", "Q", 0.9),
    ]
    margins = {
        "x": [
            {"v": "A", "value": 0.5},
            {"v": "B", "value": 0.9},
            {"v": "C", "value": 0.9},
        ],
        "y": [{"v": "P", "value": 0.767}, {"v": "Q", "value": 0.767}],
    }
    answer = grid_service.answer_for(
        cells, margins, mode="measure", hib=True, rate=True, topic_value=0.767
    )
    assert answer["kind"] == "one_cause"
    assert answer["text"] == "A · low for every column"
    assert answer["x"] == "A" and answer["y"] is None


def test_the_answer_names_one_group_whichever_way_the_grid_is_turned():
    """A row low for every column reads the same group once the axes swap
    (a column low for every row), and a line with one comparable cell (the
    rest too few) claims nothing: the worst cell is named instead."""
    rows = [
        _c("Go", "1.8", 0.30),
        _c("Go", "1.9", 0.22),
        _c("TS", "1.8", 0.70),
        _c("TS", "1.9", 0.66),
    ]
    margins = {
        "x": [{"v": "Go", "value": 0.26}, {"v": "TS", "value": 0.68}],
        "y": [{"v": "1.8", "value": 0.5}, {"v": "1.9", "value": 0.44}],
    }

    def answer(cells, margin):
        return grid_service.answer_for(
            cells, margin, mode="measure", hib=True, rate=True, topic_value=0.52
        )

    assert answer(rows, margins)["text"] == "Go · low for every column"
    swapped = [{**c, "x": c["y"], "y": c["x"]} for c in rows]
    turned = answer(swapped, {"x": margins["y"], "y": margins["x"]})
    assert turned["text"] == "Go · low for every row"
    assert (turned["x"], turned["y"]) == (None, "Go")

    # Only Go × 1.9 has enough units: no "every column" from one cell.
    thin = [
        _c("Go", "1.8", 0.30, n=12),
        _c("Go", "1.9", 0.22),
        _c("TS", "1.8", 0.70),
        _c("TS", "1.9", 0.66),
    ]
    assert answer(thin, margins)["text"] == "Weakest: Go × 1.9 · no group stands apart"


def test_no_gap_names_the_weakest_cell():
    cells = [
        _c("X1", "Y1", 0.80),
        _c("X1", "Y2", 0.78),
        _c("X2", "Y1", 0.82),
        _c("X2", "Y2", 0.79),
    ]
    margins = {
        "x": [{"v": "X1", "value": 0.79}, {"v": "X2", "value": 0.805}],
        "y": [{"v": "Y1", "value": 0.81}, {"v": "Y2", "value": 0.785}],
    }
    answer = grid_service.answer_for(
        cells, margins, mode="measure", hib=True, rate=True, topic_value=0.80
    )
    assert answer == {
        "text": "Weakest: X1 × Y2 · no group stands apart",
        "kind": "no_gap",
        "x": "X1",
        "y": "Y2",
    }


def test_too_few_units_to_cross():
    cells = [_c("A", "P", None, n=12), _c("A", "Q", None, n=30)]
    answer = grid_service.answer_for(
        cells, {"x": [], "y": []}, mode="measure", topic_value=0.8, unit_many="calls"
    )
    assert answer == {
        "text": "Too few calls to cross two attributes",
        "kind": "no_gap",
        "x": None,
        "y": None,
    }


def test_frequency_two_causes():
    cells = [_c("free", "eu", 0.4, ratio=6.0), _c("pro", "us", 0.05, ratio=0.4)]
    margins = {
        "x": [{"v": "free", "value": 0.15}, {"v": "pro", "value": 0.05}],
        "y": [{"v": "eu", "value": 0.15}, {"v": "us", "value": 0.05}],
    }
    answer = grid_service.answer_for(cells, margins, mode="frequency", base_rate=0.1)
    assert answer["kind"] == "two_causes"
    assert answer["text"] == "Worst: free × eu · two causes together"


def test_frequency_high_in_every_column():
    cells = [
        _c("A", "P", 0.2, ratio=2.0),
        _c("A", "Q", 0.25, ratio=2.6),
        _c("B", "P", 0.05, ratio=0.4),
    ]
    margins = {
        "x": [{"v": "A", "value": 0.24}, {"v": "B", "value": 0.05}],
        "y": [{"v": "P", "value": 0.1}, {"v": "Q", "value": 0.2}],
    }
    answer = grid_service.answer_for(cells, margins, mode="frequency", base_rate=0.1)
    assert answer == {
        "text": "A · high in every column",
        "kind": "one_cause",
        "x": "A",
        "y": None,
    }


def test_the_worse_rule_is_five_points_or_twelve_percent():
    assert grid_service._is_worse(0.05, 0.8, rate=True) is True
    assert grid_service._is_worse(0.049, 0.8, rate=True) is False
    assert grid_service._is_worse(-0.2, 0.8, rate=True) is False
    # A non-rate measure (cost per session 10): 12% of it.
    assert grid_service._is_worse(1.2, 10.0, rate=False) is True
    assert grid_service._is_worse(1.1, 10.0, rate=False) is False


# ── Service ─────────────────────────────────────────────────────────────────
def measure_topic():
    return (
        units("ap", 49, 49, repo="A", agent="P")
        + units("aq", 60, 42, repo="A", agent="Q")
        + units("bp", 60, 57, repo="B", agent="P")
        + units("bq", 60, 57, repo="B", agent="Q")
    )


def test_cells_under_50_are_too_few_and_worse_cells_are_flagged(monkeypatch):
    install(monkeypatch, measure_topic())
    result = run_grid()

    assert result["mode"] == "measure"
    # Values in order of how many units hold them.
    assert result["x"]["values"] == ["B", "A"]
    assert result["y"]["values"] == ["Q", "P"]
    few = cell(result, "A", "P")
    assert few == {
        "x": "A",
        "y": "P",
        "sessions": 49,
        "measured": 49,
        "value": None,
        "worse": False,
        "too_few": True,
    }
    worse = cell(result, "A", "Q")
    assert (
        worse["value"] == 0.7 and worse["worse"] is True and worse["too_few"] is False
    )
    fine = cell(result, "B", "P")
    assert fine["value"] == 0.95 and fine["worse"] is False


def test_a_cell_is_judged_on_its_units_with_a_reading(monkeypatch):
    """Votes on few sessions: a cell of 300 with 49 votes is too few to call
    worse, one of 300 with 50 is not."""

    def voted(prefix, votes, ok, **attrs):
        rows = units(prefix, 300, ok, **attrs)
        return [{**r, "ok": r["ok"] if i < votes else None} for i, r in enumerate(rows)]

    topic_rows = (
        voted("ap", 49, 0, repo="A", agent="P")
        + voted("aq", 50, 10, repo="A", agent="Q")
        + voted("bp", 200, 190, repo="B", agent="P")
        + voted("bq", 200, 190, repo="B", agent="Q")
    )
    install(monkeypatch, topic_rows)
    result = run_grid()

    few, worse = cell(result, "A", "P"), cell(result, "A", "Q")
    assert (few["sessions"], few["measured"]) == (300, 49)
    assert (few["too_few"], few["worse"], few["value"]) == (True, False, None)
    assert (worse["sessions"], worse["measured"]) == (300, 50)
    assert (worse["too_few"], worse["worse"], worse["value"]) == (False, True, 0.2)


def test_margins_hold_each_value_and_the_whole_topic(monkeypatch):
    install(monkeypatch, measure_topic())
    result = run_grid()
    margins = result["margins"]
    assert [(m["v"], m["sessions"]) for m in margins["x"]] == [("B", 120), ("A", 109)]
    assert margins["x"][0]["value"] == 0.95
    assert margins["x"][1]["value"] == round(91 / 109, 4)
    assert margins["all"] == {"sessions": 229, "value": round(205 / 229, 4)}
    assert result["sessions_total"] == 229
    assert result["truncated"] is False
    assert result["measure"] == {
        "id": "resolution_rate",
        "unit": "pct",
        "higher_is_better": True,
    }
    assert set(result["answer"]) == {"text", "kind", "x", "y"}


def test_a_real_not_set_value_and_missing_values_stay_apart_in_the_grid(monkeypatch):
    install(
        monkeypatch,
        units("ns", 70, 50, repo="Not set", agent="P")
        + units("ms", 55, 30, agent="P")
        + units("a", 60, 57, repo="A", agent="Q"),
    )
    result = run_grid()

    values = result["x"]["values"]
    assert values == ["Not set", "A", "Not set (no value)"]
    assert len(values) == len(set(values))
    pairs = [(c["x"], c["y"]) for c in result["cells"]]
    assert len(pairs) == len(set(pairs)) == len(values) * len(result["y"]["values"])
    margin_x = [m["v"] for m in result["margins"]["x"]]
    assert len(margin_x) == len(set(margin_x))
    assert [(m["v"], m["sessions"]) for m in result["margins"]["x"]] == [
        ("Not set", 70),
        ("A", 60),
        ("Not set (no value)", 55),
    ]
    assert cell(result, "Not set", "P")["sessions"] == 70
    assert cell(result, "Not set", "P")["value"] == round(50 / 70, 4)
    assert cell(result, "Not set (no value)", "P")["sessions"] == 55
    assert cell(result, "Not set (no value)", "P")["value"] == round(30 / 55, 4)


def test_non_rate_measures_use_the_relative_cut(monkeypatch):
    install(monkeypatch, measure_topic(), unit="usd")
    result = run_grid()
    # 0.70 against the topic's 0.8952 is 21.8% lower: worse; 0.95 is better.
    assert cell(result, "A", "Q")["worse"] is True
    assert cell(result, "B", "Q")["worse"] is False
    assert result["measure"]["unit"] == "usd"


def test_a_numeric_attribute_reads_the_catalogs_unit(monkeypatch):
    # The project-free table calls every attribute a rate; the catalog knows
    # this one is a number (a score), so the grid uses the relative cut.
    install(
        monkeypatch,
        units("ap", 60, 57, repo="A", agent="P")
        + units("aq", 60, 50, repo="A", agent="Q")
        + units("bp", 60, 57, repo="B", agent="P")
        + units("bq", 60, 57, repo="B", agent="Q"),
        unit="pct",
        describe_unit="score",
    )
    result = run_grid()
    assert result["measure"]["unit"] == "score"
    # 0.8333 against the topic's 0.9208: 8.75 points (a worse rate) but
    # 9.5% lower, under the relative cut.
    assert cell(result, "A", "Q")["worse"] is False


def test_filters_narrow_the_topics_units(monkeypatch):
    fake, split_calls = install(monkeypatch, measure_topic())
    keep = {f"bq-{i}" for i in range(55)} | {"aq-0", "nobody"}
    result = run_grid(unit_ids=keep)
    assert result["sessions_total"] == 56
    assert all(set(ids) <= keep for _unit, ids, _key in split_calls)
    assert fake.calls[0][0] == "unit_ids_for_topic"
    assert cell(result, "B", "Q")["sessions"] == 55


def test_the_cells_read_the_topics_facts_once(monkeypatch):
    """Every cell and margin is reduced from one read of the topic's facts,
    not one read per cell that sends the topic's ids each time (a support
    topic of 12k sessions took over 30 s that way)."""
    fake, _ = install(monkeypatch, measure_topic())
    result = run_grid()
    assert [call for call in fake.calls if call[0] == "facts"] == [
        ("facts", "sessions", {r["unit_id"] for r in measure_topic()})
    ]
    assert cell(result, "A", "Q")["value"] == 0.7


@pytest.mark.parametrize(
    "measure_id", ["resolution_rate", "cost_per_session", "error_share"]
)
def test_the_one_read_gives_what_the_database_measure_gives(
    observe_project, measure_id
):
    """The grid's one read of real facts (the fields the measure reads)
    reduces to the value the measures module counts in the database, for
    the whole topic and for a cell's units."""
    now = datetime.now(UTC)
    readings = [
        ("resolved", {"cost_usd": 0.02}, False),
        ("resolved", {"cost_usd": 0.04, "error_count": 1}, False),
        ("unresolved", {"cost_usd": 0.08}, True),
        ("escalated", {}, False),
    ]
    ids = []
    for index, (outcome, metrics, failed) in enumerate(readings):
        ids.append(f"grid-{index}")
        store.upsert_fact(
            observe_project,
            "sessions",
            ids[-1],
            started_at=now - timedelta(hours=index + 1),
            outcome=outcome,
            metrics=metrics,
            failure_present=failed,
        )
    window = (now - timedelta(days=1), now + timedelta(minutes=1))
    crossing = SimpleNamespace(
        project=observe_project, unit="sessions", window=window, ids=ids
    )
    by_unit = grid_service._fact_rows(crossing, measure_id)
    rows = [row for found in by_unit.values() for row in found]
    measures = grid_service.measures

    def database(unit_ids):
        facts = store.facts(
            observe_project, unit="sessions", window=window, unit_ids=set(unit_ids)
        )
        return measures.value(measure_id, facts)

    assert measures.reduce_python(measure_id, rows) == pytest.approx(database(ids))
    some = ids[1:3]
    picked = [row for uid in some for row in by_unit[store.canonical_unit_id(uid)]]
    assert measures.reduce_python(measure_id, picked) == pytest.approx(database(some))


def test_a_capped_topic_says_so(monkeypatch):
    install(monkeypatch, measure_topic(), truncated=True)
    assert run_grid()["truncated"] is True


def test_the_falls_short_lens_counts_how_often_it_happens(monkeypatch):
    topic_rows = (
        units("t-fe", 60, 0, plan="free", region="eu")
        + units("t-fu", 20, 0, plan="free", region="us")
        + units("t-pe", 10, 0, plan="pro", region="eu")
        + units("t-pu", 10, 0, plan="pro", region="us")
    )
    population = (
        topic_rows
        + units("p-fe", 140, 0, plan="free", region="eu")
        + units("p-fu", 280, 0, plan="free", region="us")
        + units("p-pe", 240, 0, plan="pro", region="eu")
        + units("p-pu", 240, 0, plan="pro", region="us")
    )
    install(monkeypatch, topic_rows, population)
    plan = {"key": "plan", "type": "attribute", "label": "Plan"}
    region = {"key": "region", "type": "attribute", "label": "Region"}
    result = run_grid(lens="short", x=plan, y=region)

    assert result["mode"] == "frequency"
    hot = cell(result, "free", "eu")
    assert hot["sessions"] == 60
    assert hot["total"] == 200
    assert hot["value"] == 0.3
    # 30% here against 40 of the other 800 units (5%): 6x the rest.
    assert hot["ratio"] == 6.0
    assert hot["worse"] is True
    few = cell(result, "free", "us")
    assert few["too_few"] is True and few["value"] is None and few["total"] == 300
    free = next(m for m in result["margins"]["x"] if m["v"] == "free")
    assert free == {"v": "free", "sessions": 80, "value": 0.16, "total": 500}
    assert result["margins"]["all"] == {"sessions": 100, "value": 0.1, "total": 1000}
    assert result["answer"]["kind"] == "two_causes"
    assert result["answer"]["text"] == "Worst: free × eu · two causes together"


# ── View ────────────────────────────────────────────────────────────────────
CANNED = {
    "mode": "measure",
    "measure": {"id": "resolution_rate", "unit": "pct", "higher_is_better": True},
    "x": {"key": "repo", "label": "Repo", "values": ["Go"], "buckets": []},
    "y": {"key": "agent", "label": "Agent", "values": ["1.9"], "buckets": []},
    "cells": [
        {
            "x": "Go",
            "y": "1.9",
            "sessions": 60,
            "value": 0.4,
            "worse": True,
            "too_few": False,
        }
    ],
    "margins": {
        "x": [{"v": "Go", "sessions": 60, "value": 0.4}],
        "y": [{"v": "1.9", "sessions": 60, "value": 0.4}],
        "all": {"sessions": 60, "value": 0.4},
    },
    "answer": {
        "text": "Weakest: Go × 1.9 · no group stands apart",
        "kind": "no_gap",
        "x": "Go",
        "y": "1.9",
    },
    "sessions_total": 60,
    "truncated": False,
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "turing_models")
    cache.clear()
    monkeypatch.setattr(store, "resolve_topic", lambda t: t)
    return settings


@pytest.fixture
def canned(monkeypatch):
    calls = []

    def fake_grid(project, the_topic, **kwargs):
        calls.append({"project": project, "topic": the_topic, **kwargs})
        return dict(CANNED)

    monkeypatch.setattr(grid_service, "grid", fake_grid)
    return calls


def post(client, project, the_topic, **body):
    payload = {
        "project_id": str(project.id),
        "topic_id": str(the_topic.id) if hasattr(the_topic, "id") else str(the_topic),
        "x": REPO,
        "y": AGENT,
        **body,
    }
    return client.post(GRID, payload, format="json")


def test_a_grid_answers_every_contract_key(auth_client, observe_project, canned):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    response = post(auth_client, observe_project, refunds, lens="feel")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert {"x", "y", "cells", "margins", "answer"} <= set(result)
    assert set(result["margins"]) == {"x", "y", "all"}
    (call,) = canned
    # The topic's own lens decides; the measure defaults; no filters.
    assert call["topic"].lens == "want"
    assert call["measure_id"] == "resolution_rate"
    assert call["unit_ids"] is None
    assert call["x"]["key"] == "repo" and call["y"]["key"] == "agent"
    start, end = call["window"]
    assert end - start == timedelta(days=7)


def test_the_same_attribute_twice_is_refused(auth_client, observe_project, canned):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    response = post(auth_client, observe_project, refunds, y=REPO)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Pick two different attributes." in str(response.content)
    assert canned == []


def test_an_attribute_that_cannot_split_is_refused(
    auth_client, observe_project, canned
):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    response = post(
        auth_client,
        observe_project,
        refunds,
        y={"key": "session_id", "type": "attribute", "value_type": "string"},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "can’t be split" in str(response.json())
    assert canned == []


def test_an_unknown_measure_is_refused(auth_client, observe_project, canned):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    response = post(auth_client, observe_project, refunds, measure="no_such_measure")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert canned == []


def test_an_unknown_topic_is_not_found(auth_client, observe_project, canned):
    live(observe_project)
    response = post(auth_client, observe_project, uuid.uuid4())
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert "Topic not found" in str(response.content)
    assert canned == []


def test_a_project_the_caller_cannot_read_is_not_found(
    auth_client, organization, user, canned
):
    other = elsewhere(organization, user)
    live(other)
    theirs = topic(other, "Refunds")
    response = post(auth_client, other, theirs)
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert canned == []


def test_topics_must_be_live(auth_client, observe_project, canned):
    refunds = topic(observe_project, "Refunds")
    response = post(auth_client, observe_project, refunds)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"
    assert canned == []


def test_a_viewer_may_read_the_grid(organization, workspace, observe_project, canned):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    client = viewer(organization, workspace)
    response = post(client, observe_project, refunds)
    assert response.status_code == status.HTTP_200_OK, response.content


def test_the_route_is_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on, canned
):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    topics_on.TOPICS_TAB = False
    assert post(auth_client, observe_project, refunds).status_code == 404
    assert canned == []


def test_a_second_identical_call_is_served_from_the_cache(
    auth_client, observe_project, canned
):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    body = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00Z"}
    first = post(auth_client, observe_project, refunds, **body)
    second = post(auth_client, observe_project, refunds, **body)
    assert first.status_code == second.status_code == status.HTTP_200_OK
    assert second.json()["result"] == first.json()["result"]
    assert len(canned) == 1
    # Another measure is another entry.
    post(auth_client, observe_project, refunds, measure="escalation_rate", **body)
    assert len(canned) == 2


def test_filters_narrow_through_the_scope(
    auth_client, observe_project, canned, monkeypatch
):
    from tracer.services.topics import scope as topic_scope

    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    seen = []

    def matching_unit_ids(project_id, unit, filters, window, limit=50000):
        seen.append((project_id, unit))
        return {"s-1", "s-2"}

    monkeypatch.setattr(topic_scope, "bound_filters", lambda request, filters: filters)
    monkeypatch.setattr(topic_scope, "matching_unit_ids", matching_unit_ids)
    flt = {
        "column_id": "status",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "ERROR",
        },
    }
    response = post(auth_client, observe_project, refunds, filters=[flt])
    assert response.status_code == status.HTTP_200_OK, response.content
    assert seen == [(str(observe_project.id), "sessions")]
    assert canned[0]["unit_ids"] == {"s-1", "s-2"}
